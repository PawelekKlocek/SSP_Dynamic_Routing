#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Analiza pomiarow static vs dynamic (logi z traffic.py i ryu-managera).

Uruchomienie (po pomiarach, bez sudo):
    python3 analyze.py
    python3 analyze.py --labels static_mid dynamic_mid --out results_mid

Czyta:
    logs/<label>/bg_*.csv, logs/<label>/burst_to_*.csv   - raporty iperf2 co 1 s (CSV)
    logs/<label>/bursts.csv                               - co wyslal generator burstow
    logs/ryu_<label>.log                                  - liczba reroute'ow

Pulapki iperf2 (UDP, wielu klientow na jednym porcie serwera), ktore analiza omija:
    - wiersze sumaryczne (port nadawcy 0, ujemne id) - dublowalyby ruch,
    - sesje, ktore nie dostaly ostatniego pakietu (FIN), dalej raportuja zera,
      a spoznione FIN-y tworza fantomowe sesje z bzdurnymi licznikami,
    - przedzialy czasu w raportach licza sie od wspolnego zegara serwera, a nowa sesja
      dostaje na starcie wsteczne raporty (zera) z tym samym znacznikiem czasu -
      czas raportu liczymy od ostatniego raportu z danymi w sesji.

Glowna metryka dla burstow: ile z wyslanego ruchu dotarlo.
    wyslane  = rate * czas trwania z bursts.csv (obciete do konca pomiaru),
    odebrane = bajty w sesji serwera sparowanej z burstem (po czasie startu).

Zapisuje do <out>/:
    summary.txt             - tabela z wynikami
    throughput.png          - laczna przepustowosc dostarczona w czasie
    burst_delivery.png      - ile dotarlo z kolejnych burstow (w czasie)
    burst_delivery_cdf.png  - rozklad dostarczenia burstow (CDF)
"""
import argparse
import csv
import glob
import os
import time
from collections import defaultdict

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

MAX_PKTS = 2000
GOOD_DELIVERY = 95.0


def parse_file(path, name):
    conns, skipped = {}, 0
    with open(path, errors='replace') as f:
        for line in f:
            p = line.strip().split(',')
            if len(p) < 14:
                continue
            try:
                if p[4] == '0' or int(p[5]) < 0:
                    skipped += 1
                    continue
                start, end = (float(x) for x in p[6].split('-'))
                if end - start > 1.5 or end <= start:
                    continue
                lost, total = max(int(p[10]), 0), int(p[11])
                if total > MAX_PKTS or lost > total:
                    skipped += 1
                    continue
                row = {
                    't': time.mktime(time.strptime(p[0], '%Y%m%d%H%M%S')),
                    'end': end,
                    'bits': int(p[7]) * 8,
                    'span': end - start,
                    'jitter': float(p[9]),
                    'lost': lost,
                    'total': total,
                }
            except ValueError:
                continue
            conns.setdefault((name, p[3], p[4], p[5]), []).append(row)

    for rows in conns.values():
        rows.sort(key=lambda r: r['end'])
        data = [r for r in rows if r['bits'] > 0]
        ref = data[-1] if data else rows[-1]
        for r in rows:
            r['ta'] = ref['t'] - (ref['end'] - r['end'])
        rows[0]['first_data'] = min(r['t'] for r in data) if data else None
    return conns, skipped


def load(logdir, label):
    out = {'bg': {}, 'burst': {}, 'skipped': 0}
    for kind, pattern in (('bg', 'bg_*.csv'), ('burst', 'burst_to_*.csv')):
        for path in sorted(glob.glob(os.path.join(logdir, label, pattern))):
            conns, skipped = parse_file(path, os.path.basename(path))
            out[kind].update(conns)
            out['skipped'] += skipped
    return out


def load_bursts(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [{'t': float(r['time']), 'dst': r['dst'], 'rate': float(r['rate_mbps']),
                 'dur': float(r['duration_s'])} for r in csv.DictReader(f)]


def match_bursts(burst_conns, bursts, t_end):
    used, out = set(), []
    for b in sorted(bursts, key=lambda x: x['t']):
        dur = min(b['dur'], t_end - b['t'])
        if dur <= 0:
            continue
        offered = b['rate'] * 1e6 * dur
        fname = 'burst_to_%s.csv' % b['dst']
        cands = [k for k, rows in burst_conns.items()
                 if k[0] == fname and k not in used and rows[0]['first_data'] is not None
                 and -1 <= rows[0]['first_data'] - b['t'] <= 3]
        got, key = 0, None
        if cands:
            key = min(cands, key=lambda k: abs(burst_conns[k][0]['first_data'] - b['t'] - 1))
            used.add(key)
            got = sum(r['bits'] for r in burst_conns[key])
        out.append({'t': b['t'], 'dst': b['dst'], 'offered': offered,
                    'got': min(got, offered), 'key': key})
    return out


def count_reroutes(path):
    if not os.path.exists(path):
        return None, None
    total = broken = 0
    with open(path, errors='replace') as f:
        for line in f:
            if '[REROUTE]' in line and 'Przeniesiono' not in line:
                total += 1
                if 'zerwana' in line:
                    broken += 1
    return total, broken


def percentile(values, q):
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(int(q / 100.0 * len(values)), len(values) - 1)]


def analyze(data, bursts, trim):
    bg_rows = [r for rows in data['bg'].values() for r in rows]
    burst_rows = [r for rows in data['burst'].values() for r in rows]
    rows = [r for r in bg_rows + burst_rows if r['bits'] > 0 and abs(r['ta'] - r['t']) <= 3]
    if not rows:
        return None

    t0 = min(r['ta'] for r in rows)
    t_end = max(r['t'] for r in rows)
    per_sec = defaultdict(float)
    for r in rows:
        per_sec[int(round(r['ta'] - t0))] += r['bits'] / r['span'] / 1e6
    secs = list(range(0, max(per_sec) + 1))
    thr = [per_sec.get(s, 0.0) for s in secs]
    core = [thr[s] for s in secs if trim <= s <= secs[-1] - trim] or thr

    matched = match_bursts(data['burst'], bursts, t_end)
    pct = [100.0 * m['got'] / m['offered'] for m in matched]
    offered = sum(m['offered'] for m in matched)
    delivered = sum(m['got'] for m in matched)

    bg_total = sum(r['total'] for r in bg_rows)
    bg_lost = sum(r['lost'] for r in bg_rows)

    return {
        'secs': secs,
        'thr': thr,
        'avg_thr': sum(core) / len(core),
        'min_thr': min(core),
        'loss_bg': 100.0 * bg_lost / bg_total if bg_total else 0.0,
        'jitter': sum(r['jitter'] for r in rows) / len(rows),
        'bursts': len(matched),
        'unmatched': sum(1 for m in matched if m['key'] is None),
        'delivered_total': 100.0 * delivered / offered if offered else 0.0,
        'loss_burst': 100.0 - (100.0 * delivered / offered if offered else 0.0),
        'bursts_good': 100.0 * sum(1 for x in pct if x >= GOOD_DELIVERY) / len(pct) if pct else 0.0,
        'delivery_med': percentile(pct, 50),
        'delivery_p10': percentile(pct, 10),
        'delivery': sorted(pct),
        'delivery_t': [(m['t'] - t0, 100.0 * m['got'] / m['offered']) for m in matched],
        'skipped': data['skipped'],
        'duration': len(secs),
    }


def summary_table(labels, res, reroutes):
    lines = [
        ('Czas pomiaru [s]', '%d', 'duration'),
        ('Śr. łączna przepustowość [Mb/s]', '%.2f', 'avg_thr'),
        ('Min. łączna przepustowość [Mb/s]', '%.2f', 'min_thr'),
        ('Straty - ruch tła [%]', '%.2f', 'loss_bg'),
        ('Straty - bursty [%]', '%.2f', 'loss_burst'),
        ('Śr. jitter [ms]', '%.3f', 'jitter'),
        ('Liczba burstów', '%d', 'bursts'),
        ('Ruch burstów, który dotarł [%]', '%.1f', 'delivered_total'),
        ('Bursty dostarczone w >= 95% [%]', '%.1f', 'bursts_good'),
        ('Dostarczenie burstu - mediana [%]', '%.1f', 'delivery_med'),
        ('Dostarczenie - najgorsze 10% burstów [%]', '%.1f', 'delivery_p10'),
        ('Pominięte wiersze iperfa (sumy/artefakty)', '%d', 'skipped'),
    ]
    width = max(len(name) for name, _, _ in lines) + 2
    out = ['%-*s' % (width, '') + ''.join('%14s' % l for l in labels)]
    for name, fmt, key in lines:
        out.append('%-*s' % (width, name) + ''.join('%14s' % (fmt % res[l][key]) for l in labels))
    out.append('%-*s' % (width, 'Reroute\'y (w tym z awarii łącza)') + ''.join(
        '%14s' % ('-' if reroutes[l][0] is None else '%d (%d)' % reroutes[l]) for l in labels))
    return '\n'.join(out)


def plot_throughput(labels, res, path):
    plt.figure(figsize=(10, 4.5))
    for l in labels:
        plt.plot(res[l]['secs'], res[l]['thr'], label=l, linewidth=1.3)
    plt.xlabel('Czas od startu ruchu [s]')
    plt.ylabel('Mb/s')
    plt.title('Łączna przepustowość dostarczona do odbiorców')
    plt.grid(alpha=0.3)
    plt.legend()
    plt.tight_layout()
    plt.savefig(path, dpi=150)
    plt.close()


def plot_delivery_time(labels, res, path):
    plt.figure(figsize=(10, 4.5))
    for l, marker in zip(labels, ('o', 's', '^', 'D')):
        pts = res[l]['delivery_t']
        plt.plot([p[0] for p in pts], [p[1] for p in pts], marker=marker, linestyle='-',
                 linewidth=0.8, markersize=4, label=l)
    plt.xlabel('Start burstu od początku ruchu [s]')
    plt.ylabel('Dotarło z burstu [%]')
    plt.title('Dostarczenie kolejnych burstów')
    plt.ylim(0, 105)
    plt.grid(alpha=0.3)
    plt.legend(loc='lower left')
    plt.tight_layout()
    plt.savefig(path, dpi=150)
    plt.close()


def plot_cdf(labels, res, path):
    plt.figure(figsize=(7, 4.5))
    for l in labels:
        xs = res[l]['delivery']
        if xs:
            ys = [(i + 1) / len(xs) for i in range(len(xs))]
            plt.step(xs, ys, where='post', label='%s (%d burstów)' % (l, len(xs)), linewidth=1.5)
    plt.xlabel('Ile z burstu dotarło do odbiorcy [%]')
    plt.ylabel('Odsetek burstów (CDF)')
    plt.title('Dostarczenie burstów (im bardziej w prawo, tym lepiej)')
    plt.xlim(0, 101)
    plt.ylim(0, 1.02)
    plt.grid(alpha=0.3)
    plt.legend(loc='upper left')
    plt.tight_layout()
    plt.savefig(path, dpi=150)
    plt.close()


def main():
    p = argparse.ArgumentParser(description='Porównanie pomiarów static vs dynamic')
    p.add_argument('--labels', nargs='+', default=['static', 'dynamic'], help='nazwy pomiarów (katalogi w logs/)')
    p.add_argument('--logs', default='logs', help='katalog z logami')
    p.add_argument('--out', default='results', help='gdzie zapisać tabelę i wykresy')
    p.add_argument('--trim', type=int, default=5, help='ile sekund pominąć na początku i końcu przy średnich')
    args = p.parse_args()

    res, reroutes = {}, {}
    for label in args.labels:
        data = load(args.logs, label)
        bursts = load_bursts(os.path.join(args.logs, label, 'bursts.csv'))
        r = analyze(data, bursts, args.trim)
        if r is None:
            print('Brak danych w %s/%s/ - pomijam ten pomiar.' % (args.logs, label))
            continue
        res[label] = r
        reroutes[label] = count_reroutes(os.path.join(args.logs, 'ryu_%s.log' % label))
        print('Wczytano %s: %d burstów z generatora, sparowano %d, pominięto %d wierszy iperfa.'
              % (label, r['bursts'], r['bursts'] - r['unmatched'], r['skipped']))

    labels = [l for l in args.labels if l in res]
    if not labels:
        print('Nie ma czego analizować. Najpierw puść pomiary traffic.py.')
        return

    os.makedirs(args.out, exist_ok=True)
    for old in ('burst_loss_cdf.png', 'loss.png'):
        if os.path.exists(os.path.join(args.out, old)):
            os.remove(os.path.join(args.out, old))

    table = summary_table(labels, res, reroutes)
    with open(os.path.join(args.out, 'summary.txt'), 'w') as f:
        f.write(table + '\n')

    plot_throughput(labels, res, os.path.join(args.out, 'throughput.png'))
    plot_delivery_time(labels, res, os.path.join(args.out, 'burst_delivery.png'))
    plot_cdf(labels, res, os.path.join(args.out, 'burst_delivery_cdf.png'))

    print()
    print(table)
    print()
    print('Zapisane w %s/: summary.txt, throughput.png, burst_delivery.png, burst_delivery_cdf.png'
          % args.out)


if __name__ == '__main__':
    main()
