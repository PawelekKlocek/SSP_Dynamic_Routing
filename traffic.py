#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generator ruchu dla topologii z links.json (Mininet + iperf2, UDP).

  1. Tlo      - kazdy host wysyla do kazdego (6 hostow = 30 par) staly strumien UDP;
                trwa "w nieskonczonosc" (albo przez --duration).
  2. Bursty   - jeden host (domyslnie h1) co kilka sekund odpala nowy flow UDP
                do losowego hosta, z losowym rate i czasem trwania (staly seed).

Skrypt sam stawia siec (zamiast topo.py). Kontroler Ryu musi juz dzialac.

Uruchomienie:
    sudo python3 traffic.py                                  # ruch bez konca, Ctrl+C konczy
    sudo python3 traffic.py --duration 120 --label dynamic   # pomiar 120 s
    sudo python3 traffic.py --cli                            # ruch + CLI Mininetu (bursty tylko do pliku)

Logi (CSV iperf2, raport co 1 s): logs/<label>/
    bg_hX_to_hY.csv   - ruch tla od hX do hY (zapisany po stronie odbiorcy)
    burst_to_hY.csv   - bursty odebrane przez hY
    bursts.csv        - kiedy, skad, dokad, ile Mb/s i jak dlugo trwal kazdy burst
"""
import argparse
import os
import random
import subprocess
import threading
import time

from mininet.cli import CLI
from mininet.link import TCLink
from mininet.log import info, setLogLevel
from mininet.net import Mininet
from mininet.node import OVSSwitch, RemoteController

from topo import DynamicRoutingTopo

HERE = os.path.dirname(os.path.abspath(__file__))
BG_PORT_BASE = 5000
BURST_PORT = 5100
FOREVER = 86400


def say(msg):
    info('[%s] %s\n' % (time.strftime('%H:%M:%S'), msg))


def num(host):
    return int(host.name[1:])


def start_servers(hosts, logdir):
    procs = []
    for dst in hosts:
        for src in hosts:
            if src is dst:
                continue
            f = open(os.path.join(logdir, 'bg_%s_to_%s.csv' % (src.name, dst.name)), 'w')
            procs.append(dst.popen(['stdbuf', '-oL', 'iperf', '-s', '-u', '-p', str(BG_PORT_BASE + num(src)),
                                    '-i', '1', '-y', 'C'],
                                   stdout=f, stderr=subprocess.STDOUT))
        f = open(os.path.join(logdir, 'burst_to_%s.csv' % dst.name), 'w')
        procs.append(dst.popen(['stdbuf', '-oL', 'iperf', '-s', '-u', '-p', str(BURST_PORT), '-i', '1', '-y', 'C'],
                               stdout=f, stderr=subprocess.STDOUT))
    say('Serwery iperf działają na wszystkich %d hostach' % len(hosts))
    return procs


def udp_client(src, dst, port, rate_mbps, duration):
    return src.popen(['iperf', '-c', dst.IP(), '-u', '-p', str(port),
                      '-b', '%.2fM' % rate_mbps, '-t', str(int(duration))],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def start_background(hosts, rate, duration):
    procs = []
    for src in hosts:
        for dst in hosts:
            if src is not dst:
                procs.append(udp_client(src, dst, BG_PORT_BASE + num(src), rate, duration))
    say('Ruch tła wystartował: %d strumieni po %.1f Mb/s (każdy host do każdego)'
        % (len(procs), rate))
    return procs


def burst_loop(src, others, args, rng, stop, procs, logdir, quiet):
    with open(os.path.join(logdir, 'bursts.csv'), 'w') as log:
        log.write('time,src,dst,rate_mbps,duration_s\n')
        while not stop.is_set():
            dst = rng.choice(others)
            rate = rng.uniform(*args.burst_rate)
            dur = rng.randint(*args.burst_time)
            procs.append(udp_client(src, dst, BURST_PORT, rate, dur))
            log.write('%.3f,%s,%s,%.2f,%d\n' % (time.time(), src.name, dst.name, rate, dur))
            log.flush()
            active = sum(1 for p in procs if p.poll() is None)
            if not quiet:
                say('Nowy burst: %s → %s, %.1f Mb/s przez %d s (aktywnych burstów: %d)'
                    % (src.name, dst.name, rate, dur, active))
            stop.wait(rng.uniform(*args.gap))


def main():
    p = argparse.ArgumentParser(description='Generator ruchu: tło każdy-z-każdym + bursty z jednego hosta')
    p.add_argument('--ip', default='127.0.0.1', help='adres kontrolera')
    p.add_argument('--port', type=int, default=6633, help='port kontrolera')
    p.add_argument('--label', default='run', help='nazwa katalogu z logami, np. static albo dynamic')
    p.add_argument('--duration', type=int, default=0, help='czas pomiaru w sekundach (0 = ruch bez końca, Ctrl+C kończy)')
    p.add_argument('--cli', action='store_true', help='otwórz CLI Mininetu; bursty idą wtedy tylko do bursts.csv')
    p.add_argument('--warmup', type=float, default=10, help='ile sekund czekać na wykrycie łączy')
    p.add_argument('--bg-rate', type=float, default=0.5, help='Mb/s dla każdej pary w ruchu tła')
    p.add_argument('--burst-host', default='h1', help='host, który generuje bursty')
    p.add_argument('--gap', type=float, nargs=2, default=[2, 5], help='odstęp między burstami w s (min max)')
    p.add_argument('--burst-rate', type=float, nargs=2, default=[2, 6], help='rate burstu w Mb/s (min max)')
    p.add_argument('--burst-time', type=int, nargs=2, default=[10, 30], help='czas trwania burstu w s (min max)')
    p.add_argument('--seed', type=int, default=42, help='seed, żeby static i dynamic dostały ten sam scenariusz')
    args = p.parse_args()

    setLogLevel('info')
    logdir = os.path.join(HERE, 'logs', args.label)
    os.makedirs(logdir, exist_ok=True)

    net = Mininet(topo=DynamicRoutingTopo(), switch=OVSSwitch, link=TCLink,
                  controller=None, autoSetMacs=True)
    net.addController('c0', controller=RemoteController, ip=args.ip, port=args.port)
    net.start()

    servers, procs, burst_procs = [], [], []
    stop = threading.Event()
    try:
        say('Sieć wstała. Czekam %.0f s, aż kontroler wykryje łącza...' % args.warmup)
        time.sleep(args.warmup)
        say('Sprawdzam łączność (ping każdy z każdym)...')
        net.pingAll()

        hosts = net.hosts
        servers += start_servers(hosts, logdir)
        time.sleep(1)
        procs += start_background(hosts, args.bg_rate, args.duration or FOREVER)

        src = net.get(args.burst_host)
        others = [h for h in hosts if h is not src]
        say('Generator burstów rusza na %s: nowy flow co %g–%g s, %g–%g Mb/s, %d–%d s'
            % (src.name, args.gap[0], args.gap[1], args.burst_rate[0], args.burst_rate[1],
               args.burst_time[0], args.burst_time[1]))
        t = threading.Thread(target=burst_loop, daemon=True,
                             args=(src, others, args, random.Random(args.seed),
                                   stop, burst_procs, logdir, args.cli))
        t.start()

        if args.duration:
            say('Pomiar potrwa %d s. Logi zapisuję do logs/%s/' % (args.duration, args.label))
            time.sleep(args.duration)
        elif args.cli:
            say('Ruch leci. Bursty zapisuję tylko do logs/%s/bursts.csv, żeby nie mieszały się z CLI.'
                % args.label)
            say('Wpisz exit albo naciśnij Ctrl+D, żeby zakończyć.')
            CLI(net)
        else:
            say('Ruch leci bez końca. Logi zapisuję do logs/%s/. Ctrl+C kończy.' % args.label)
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        info('\n')
    finally:
        say('Zatrzymuję ruch i sprzątam...')
        stop.set()
        for proc in procs + burst_procs:
            if proc.poll() is None:
                proc.terminate()
        time.sleep(2)
        for proc in servers:
            if proc.poll() is None:
                proc.terminate()
        time.sleep(1)
        net.stop()
        say('Gotowe. Wyniki są w logs/%s/' % args.label)


if __name__ == '__main__':
    main()
