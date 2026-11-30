# -*- coding: utf-8 -*-
"""
Dynamiczny routing zalezny od obciazenia laczy - aplikacja Ryu (OpenFlow 1.3).

Uruchomienie (tryb dynamiczny):
    ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py

Tryb porownawczy (statyczny Dijkstra po liczbie skokow, bez przelaczania):
    ROUTING_MODE=static ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py

Jak to dziala:
  1. Topologia   - ryu.topology (LLDP) wykrywa lacza i buduje graf skierowany switchy (networkx).
                   Raz wykryte lacze znika z grafu tylko po PortStatus "port down" z OVS,
                   a nie po zgubionym LLDP - przy duzym obciazeniu tc gubi pakiety LLDP
                   i Ryu falszywie uznawal dzialajace lacza za zerwane.
  2. Telemetria  - co POLL_INTERVAL s:
                   OFPPortStatsRequest -> zajetosc kazdego lacza (EMA z roznicy tx_bytes),
                   OFPFlowStatsRequest -> predkosc kazdego flowu (na pierwszym switchu sciezki).
  3. Wagi        - w(l) = 1 / (C(l) - B_used(l) + eps)   (odwrotnosc pasma rezydualnego).
  4. Routing     - kazdy flow (IP src/dst, protokol, porty UDP/TCP) dostaje wlasna sciezke:
                   Dijkstra po wagach, reguly instalowane od konca sciezki do poczatku.
  5. Rebalancing - histereza dwoch progow: reroute startuje, gdy jakies lacze na sciezce
                   flowu przekracza UTIL_THRESHOLD (80%), a cel to zbicie go do UTIL_TARGET (70%).
                   Nowa sciezka po przeniesieniu tez musi zostac ponizej UTIL_TARGET
                   (wiec elastyczny TCP nie ucieka na wezsza sciezke).
                   Wybierany jest najmniejszy flow, ktory sam zbija lacze do celu; jesli takiego
                   nie ma, najwiekszy, ktory sie miesci. Jeden reroute na cykl + czasy
                   wstrzymania chronia przed flappingiem.
                   Zerwana sciezka: wszystkie jej flowy (takze swieze) sa przenoszone od razu,
                   a przewidywane obciazenie jest doliczane na biezaco, zeby nie trafily
                   na jedna sciezke.
  6. ARP         - proxy ARP w kontrolerze + flood tylko na porty hostow,
                   wiec petle w topologii nie powoduja burzy broadcastowej.
"""
import json
import os
import time

import networkx as nx

from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import (CONFIG_DISPATCHER, DEAD_DISPATCHER,
                                    MAIN_DISPATCHER, set_ev_cls)
from ryu.lib import hub
from ryu.lib.packet import arp, ether_types, ethernet, ipv4, packet, tcp, udp
from ryu.ofproto import ofproto_v1_3
from ryu.topology import event as topo_event
from ryu.topology.api import get_link, get_switch

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'links.json')
MODE = os.environ.get('ROUTING_MODE', 'dynamic').lower()

POLL_INTERVAL = 2.0
EMA_ALPHA = 0.5
UTIL_THRESHOLD = 0.8
UTIL_TARGET = 0.7
MIN_FLOW_MBPS = 0.2
FLOW_COOLDOWN = 6.0
GLOBAL_HOLDDOWN = 6.0
DISCOVERY_DELAY = 5.0
EPS = 0.01
FLOW_IDLE_TIMEOUT = 15
PRIO_FLOW = 10
OFPP_MAX = 0xffffff00
PROTO_NAME = {1: 'icmp', 6: 'tcp', 17: 'udp'}


class LoadAwareRouter(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.dynamic = MODE != 'static'

        self.datapaths = {}
        self.graph = nx.DiGraph()
        self.switch_ports = {}
        self.link_ports = set()
        self.known_links = {}
        self.down_ports = set()

        self.hosts = {}
        self.arp_table = {}

        self.port_bytes = {}
        self.port_rate = {}

        self.flows = {}
        self.last_reroute = 0.0
        self.first_seen = None

        self.default_bw = 10.0
        self.ip_name = {}
        self.capacity = self._load_config()

        self.logger.info('Tryb routingu: %s',
                         'DYNAMICZNY (load-aware, per-flow)' if self.dynamic
                         else 'STATYCZNY (hop count, per-flow)')
        self.monitor_thread = hub.spawn(self._monitor)

    def _load_config(self):
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        self.default_bw = float(cfg.get('default_bw', 10))
        self.ip_name = {h['ip'].split('/')[0]: h['name'] for h in cfg.get('hosts', [])}
        cap = {}
        for link in cfg['links']:
            a, b = self._dpid(link['a']), self._dpid(link['b'])
            bw = float(link.get('bw', self.default_bw))
            cap[(a, b)] = cap[(b, a)] = bw
        return cap

    @staticmethod
    def _dpid(name):
        return int(''.join(c for c in name if c.isdigit()))

    def _add_flow(self, dp, priority, match, actions, idle=0, flags=0):
        parser, ofp = dp.ofproto_parser, dp.ofproto
        inst = [parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions)]
        dp.send_msg(parser.OFPFlowMod(datapath=dp, priority=priority, match=match,
                                      instructions=inst, idle_timeout=idle, flags=flags))

    def _packet_out(self, dp, port, data):
        parser, ofp = dp.ofproto_parser, dp.ofproto
        dp.send_msg(parser.OFPPacketOut(datapath=dp, buffer_id=ofp.OFP_NO_BUFFER,
                                        in_port=ofp.OFPP_CONTROLLER,
                                        actions=[parser.OFPActionOutput(port)], data=data))

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def _switch_features(self, ev):
        dp = ev.msg.datapath
        parser, ofp = dp.ofproto_parser, dp.ofproto
        self._add_flow(dp, 0, parser.OFPMatch(),
                       [parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)])
        self._add_flow(dp, 1, parser.OFPMatch(eth_type=ether_types.ETH_TYPE_IPV6), [])

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def _state_change(self, ev):
        dp = ev.datapath
        if ev.state == MAIN_DISPATCHER:
            self.datapaths[dp.id] = dp
            if self.first_seen is None:
                self.first_seen = time.time()
        elif ev.state == DEAD_DISPATCHER:
            self.datapaths.pop(dp.id, None)

    @set_ev_cls([topo_event.EventSwitchEnter, topo_event.EventSwitchLeave,
                 topo_event.EventLinkAdd, topo_event.EventLinkDelete])
    def _topology_changed(self, ev):
        for l in get_link(self, None):
            self.known_links[(l.src.dpid, l.dst.dpid)] = (l.src.port_no, l.dst.port_no)
        self._rebuild_graph()

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def _port_status(self, ev):
        msg = ev.msg
        ofp = msg.datapath.ofproto
        port = msg.desc
        key = (msg.datapath.id, port.port_no)
        down = (msg.reason == ofp.OFPPR_DELETE or bool(port.state & ofp.OFPPS_LINK_DOWN)
                or bool(port.config & ofp.OFPPC_PORT_DOWN))
        if down == (key in self.down_ports):
            return
        if down:
            self.down_ports.add(key)
        else:
            self.down_ports.discard(key)
        peer = next(('s%d-s%d' % (u, v) for (u, v), (pu, _) in self.known_links.items()
                     if (u, pu) == key), None)
        self.logger.info('[PORT] s%d port %d %s%s', key[0], key[1], 'down' if down else 'up',
                         ' (łącze %s)' % peer if peer else '')
        self._rebuild_graph()

    def _rebuild_graph(self):
        g = nx.DiGraph()
        self.switch_ports = {}
        for sw in get_switch(self, None):
            g.add_node(sw.dp.id)
            self.switch_ports[sw.dp.id] = {p.port_no for p in sw.ports if p.port_no < OFPP_MAX}

        self.link_ports = set()
        for (u, v), (pu, pv) in self.known_links.items():
            if u not in g or v not in g:
                continue
            self.link_ports.add((u, pu))
            if (u, pu) in self.down_ports or (v, pv) in self.down_ports:
                continue
            g.add_edge(u, v, port=pu, weight=1.0)

        changed = (set(g.nodes) != set(self.graph.nodes)
                   or set(g.edges) != set(self.graph.edges))
        self.graph = g
        self._update_weights()
        if changed:
            self.logger.info('[TOPO] %d switchy, %d łączy',
                             g.number_of_nodes(), g.number_of_edges() // 2)

    def _edge_ports(self, dpid):
        return [p for p in self.switch_ports.get(dpid, ()) if (dpid, p) not in self.link_ports]

    def _monitor(self):
        while True:
            for dp in list(self.datapaths.values()):
                parser, ofp = dp.ofproto_parser, dp.ofproto
                dp.send_msg(parser.OFPPortStatsRequest(dp, 0, ofp.OFPP_ANY))
                if self.dynamic:
                    dp.send_msg(parser.OFPFlowStatsRequest(dp))
            hub.sleep(POLL_INTERVAL)
            self._update_weights()
            self._log_links()
            if self.dynamic:
                self._rebalance()

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def _port_stats_reply(self, ev):
        dpid = ev.msg.datapath.id
        for stat in ev.msg.body:
            key = (dpid, stat.port_no)
            now = stat.duration_sec + stat.duration_nsec / 1e9
            prev = self.port_bytes.get(key)
            self.port_bytes[key] = (stat.tx_bytes, now)
            if prev is None or now <= prev[1]:
                continue
            rate = (stat.tx_bytes - prev[0]) * 8 / (now - prev[1]) / 1e6
            old = self.port_rate.get(key, rate)
            self.port_rate[key] = EMA_ALPHA * rate + (1 - EMA_ALPHA) * old

    @set_ev_cls(ofp_event.EventOFPFlowStatsReply, MAIN_DISPATCHER)
    def _flow_stats_reply(self, ev):
        dpid = ev.msg.datapath.id
        for stat in ev.msg.body:
            if stat.priority != PRIO_FLOW:
                continue
            info = self.flows.get(self._key_from_match(stat.match))
            if info is None or info['path'][0] != dpid:
                continue
            now = stat.duration_sec + stat.duration_nsec / 1e9
            prev = info.get('bytes')
            info['bytes'] = (stat.byte_count, now)
            if prev is None or now <= prev[1] or stat.byte_count < prev[0]:
                continue
            rate = (stat.byte_count - prev[0]) * 8 / (now - prev[1]) / 1e6
            info['rate'] = EMA_ALPHA * rate + (1 - EMA_ALPHA) * info.get('rate', rate)

    def _capacity(self, u, v):
        return self.capacity.get((u, v), self.default_bw)

    def _used(self, u, v):
        return self.port_rate.get((u, self.graph[u][v]['port']), 0.0)

    def _residual(self, u, v):
        return max(self._capacity(u, v) - self._used(u, v), 0.0)

    def _update_weights(self):
        for u, v, data in self.graph.edges(data=True):
            data['weight'] = 1.0 / (self._residual(u, v) + EPS) if self.dynamic else 1.0

    def _log_links(self):
        busy = []
        for u, v in self.graph.edges():
            used, cap = self._used(u, v), self._capacity(u, v)
            if used > 0.5:
                busy.append('s%d->s%d %.1f/%.0f (%d%%)' % (u, v, used, cap, 100 * used / cap))
        if busy:
            self.logger.info('[LOAD] ' + ' | '.join(sorted(busy)))

    @staticmethod
    def _flow_key(pkt, ip_pkt):
        l4 = pkt.get_protocol(udp.udp) or pkt.get_protocol(tcp.tcp)
        sport, dport = (l4.src_port, l4.dst_port) if l4 else (0, 0)
        return (ip_pkt.src, ip_pkt.dst, ip_pkt.proto, sport, dport)

    @staticmethod
    def _key_from_match(m):
        if 'ipv4_src' not in m or 'ip_proto' not in m:
            return None
        proto = m['ip_proto']
        sport = dport = 0
        if proto == 6 and 'tcp_src' in m:
            sport, dport = m['tcp_src'], m['tcp_dst']
        elif proto == 17 and 'udp_src' in m:
            sport, dport = m['udp_src'], m['udp_dst']
        return (m['ipv4_src'], m['ipv4_dst'], proto, sport, dport)

    @staticmethod
    def _match(parser, key):
        ip_src, ip_dst, proto, sport, dport = key
        fields = dict(eth_type=ether_types.ETH_TYPE_IP, ipv4_src=ip_src, ipv4_dst=ip_dst,
                      ip_proto=proto)
        if proto == 6:
            fields.update(tcp_src=sport, tcp_dst=dport)
        elif proto == 17:
            fields.update(udp_src=sport, udp_dst=dport)
        return parser.OFPMatch(**fields)

    def _fmt_flow(self, key):
        ip_src, ip_dst, proto, sport, dport = key
        a, b = self.ip_name.get(ip_src, ip_src), self.ip_name.get(ip_dst, ip_dst)
        name = PROTO_NAME.get(proto, 'ip/%d' % proto)
        if proto in (6, 17):
            return '%s:%d → %s:%d %s' % (a, sport, b, dport, name)
        return '%s → %s %s' % (a, b, name)

    @staticmethod
    def _n_flows(n):
        if n == 1:
            return '1 flow'
        if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
            return '%d flowy' % n
        return '%d flowów' % n

    @staticmethod
    def _fmt(path):
        return '-'.join('s%d' % d for d in path)

    def _shortest_path(self, src_dpid, dst_dpid, weight='weight'):
        try:
            return nx.shortest_path(self.graph, src_dpid, dst_dpid, weight=weight)
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return None

    def _path_edges(self, path):
        return list(zip(path[:-1], path[1:]))

    def _path_valid(self, path):
        return all(self.graph.has_edge(u, v) for u, v in self._path_edges(path))

    def _path_util(self, path):
        return max((self._used(u, v) / self._capacity(u, v) for u, v in self._path_edges(path)),
                   default=0.0)

    def _best_path(self, src_dpid, dst_dpid, own, rate):
        def weight(u, v, _):
            return 1.0 / (self._residual(u, v) + (rate if (u, v) in own else 0.0) + EPS)
        return self._shortest_path(src_dpid, dst_dpid, weight)

    def _install_path(self, key, info, path):
        dst_port = self.hosts[info['dst']][1]
        hops = []
        for i, dpid in enumerate(path):
            out = self.graph[dpid][path[i + 1]]['port'] if i < len(path) - 1 else dst_port
            hops.append((i, dpid, out))
        for i, dpid, out in reversed(hops):
            dp = self.datapaths.get(dpid)
            if dp is None:
                continue
            parser = dp.ofproto_parser
            flags = dp.ofproto.OFPFF_SEND_FLOW_REM if i == 0 else 0
            self._add_flow(dp, PRIO_FLOW, self._match(parser, key),
                           [parser.OFPActionOutput(out)], idle=FLOW_IDLE_TIMEOUT, flags=flags)

    def _route(self, key, src, dst, data):
        prev = self.flows.get(key)
        if prev and time.time() - prev['t'] < 1.0:
            self._deliver(dst, data)
            return
        path = self._shortest_path(self.hosts[src][0], self.hosts[dst][0])
        if path is None:
            return
        info = {'src': src, 'dst': dst, 'path': path, 't': time.time(), 'rate': 0.0}
        self.flows[key] = info
        self._install_path(key, info, path)
        if prev is None or prev['path'] != path:
            self.logger.info('[ROUTE] %s przez %s', self._fmt_flow(key), self._fmt(path))
        self._deliver(dst, data)

    def _path_excess(self, path):
        return max((self._used(u, v) - UTIL_TARGET * self._capacity(u, v)
                    for u, v in self._path_edges(path)), default=0.0)

    def _util_after(self, path, own, rate):
        return max(((self._used(u, v) + (0.0 if (u, v) in own else rate)) / self._capacity(u, v)
                    for u, v in self._path_edges(path)), default=0.0)

    def _shift_load(self, path, rate):
        for u, v in self._path_edges(path):
            if self.graph.has_edge(u, v):
                k = (u, self.graph[u][v]['port'])
                self.port_rate[k] = max(self.port_rate.get(k, 0.0) + rate, 0.0)

    def _move(self, key, info, new_path, now):
        rate = info.get('rate', 0.0)
        self._shift_load(info['path'], -rate)
        self._shift_load(new_path, rate)
        self._update_weights()
        self._install_path(key, info, new_path)
        info.update(path=new_path, t=now)
        info.pop('bytes', None)

    def _rebalance(self):
        now = time.time()
        if now - self.last_reroute < GLOBAL_HOLDDOWN:
            return

        broken, fixable = [], []
        for key, info in self.flows.items():
            path = info['path']
            if len(path) < 2:
                continue
            if info['src'] not in self.hosts or info['dst'] not in self.hosts:
                continue
            if not self._path_valid(path):
                broken.append(key)
                continue
            if now - info['t'] < FLOW_COOLDOWN:
                continue
            rate = info.get('rate', 0.0)
            if self._path_util(path) <= UTIL_THRESHOLD or rate < MIN_FLOW_MBPS:
                continue
            excess = self._path_excess(path)
            own = set(self._path_edges(path))
            new_path = self._best_path(path[0], path[-1], own, rate)
            if not new_path or new_path == path:
                continue
            after = self._util_after(new_path, own, rate)
            if after <= UTIL_TARGET:
                fixable.append((key, rate, excess, new_path, after))

        if broken:
            moved = 0
            for key in sorted(broken, key=lambda k: -self.flows[k].get('rate', 0.0)):
                info = self.flows[key]
                old = info['path']
                new_path = self._shortest_path(old[0], old[-1])
                if not new_path:
                    continue
                self._move(key, info, new_path, now)
                moved += 1
                self.logger.info('[REROUTE] %s (%.1f Mb/s): ścieżka %s jest zerwana => %s',
                                 self._fmt_flow(key), info.get('rate', 0.0),
                                 self._fmt(old), self._fmt(new_path))
            if moved:
                self.logger.info('[REROUTE] Przeniesiono %s z zerwanej ścieżki', self._n_flows(moved))
                self.last_reroute = now
            return

        if not fixable:
            return
        enough = [c for c in fixable if c[1] >= c[2]]
        key, rate, excess, new_path, after = (min(enough, key=lambda c: c[1]) if enough
                                              else max(fixable, key=lambda c: c[1]))
        info = self.flows[key]
        old = info['path']
        util = self._path_util(old)
        self._move(key, info, new_path, now)
        self.last_reroute = now
        self.logger.info('[REROUTE] %s (%.1f Mb/s): %s zajęta w %.0f%% (do zbicia %.1f Mb/s) '
                         '=> %s, po przeniesieniu max %.0f%%',
                         self._fmt_flow(key), rate, self._fmt(old), 100 * util, excess,
                         self._fmt(new_path), 100 * after)

    @set_ev_cls(ofp_event.EventOFPFlowRemoved, MAIN_DISPATCHER)
    def _flow_removed(self, ev):
        msg = ev.msg
        if msg.reason != msg.datapath.ofproto.OFPRR_IDLE_TIMEOUT:
            return
        key = self._key_from_match(msg.match)
        info = self.flows.get(key)
        if info and info['path'][0] == msg.datapath.id:
            self.flows.pop(key)
            self.logger.info('[EXPIRE] %s', self._fmt_flow(key))

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def _packet_in(self, ev):
        msg = ev.msg
        dp = msg.datapath
        in_port = msg.match['in_port']
        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)

        if eth is None or eth.ethertype in (ether_types.ETH_TYPE_LLDP, ether_types.ETH_TYPE_IPV6):
            return
        if self.first_seen is None or time.time() - self.first_seen < DISCOVERY_DELAY:
            return
        if (dp.id, in_port) in self.link_ports:
            return

        src, dst = eth.src, eth.dst
        if src not in self.hosts:
            self.hosts[src] = (dp.id, in_port)
            self.logger.info('[HOST] %s @ s%d port %d', src, dp.id, in_port)

        arp_pkt = pkt.get_protocol(arp.arp)
        if arp_pkt:
            self.arp_table[arp_pkt.src_ip] = src
            self._handle_arp(dp, in_port, eth, arp_pkt, msg.data)
            return

        ip_pkt = pkt.get_protocol(ipv4.ipv4)
        if ip_pkt:
            self.arp_table[ip_pkt.src] = src

        if dst not in self.hosts:
            self._flood(msg.data, dp.id, in_port)
        elif ip_pkt is None:
            self._deliver(dst, msg.data)
        else:
            self._route(self._flow_key(pkt, ip_pkt), src, dst, msg.data)

    def _handle_arp(self, dp, in_port, eth, req, data):
        if req.opcode == arp.ARP_REQUEST and req.dst_ip in self.arp_table:
            target_mac = self.arp_table[req.dst_ip]
            reply = packet.Packet()
            reply.add_protocol(ethernet.ethernet(dst=req.src_mac, src=target_mac,
                                                 ethertype=ether_types.ETH_TYPE_ARP))
            reply.add_protocol(arp.arp(opcode=arp.ARP_REPLY, src_mac=target_mac, src_ip=req.dst_ip,
                                       dst_mac=req.src_mac, dst_ip=req.src_ip))
            reply.serialize()
            self._packet_out(dp, in_port, reply.data)
        elif eth.dst in self.hosts:
            self._deliver(eth.dst, data)
        else:
            self._flood(data, dp.id, in_port)

    def _deliver(self, dst_mac, data):
        dpid, port = self.hosts[dst_mac]
        dp = self.datapaths.get(dpid)
        if dp is not None:
            self._packet_out(dp, port, data)

    def _flood(self, data, in_dpid, in_port):
        for dpid, dp in self.datapaths.items():
            for port in self._edge_ports(dpid):
                if (dpid, port) != (in_dpid, in_port):
                    self._packet_out(dp, port, data)
