# Instrukcja uruchomienia

## Instalacja (raz)
```bash
sudo apt install mininet openvswitch-switch iperf python3-networkx python3-matplotlib
pip3 install ryu==4.34 eventlet==0.30.2
```

## Przygotowanie
```bash
cd SSP_Dynamic_Routing
mkdir -p logs && sudo chown -R $USER logs
```

## Demo ruchu

T1:
```bash
ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu.log
```

T2:
```bash
sudo mn -c
sudo python3 traffic.py
```

Koniec: Ctrl+C w T2, potem w T1.

## Demo awarii łącza

T1:
```bash
ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu.log
```

T2:
```bash
sudo mn -c
sudo python3 traffic.py --cli
```

W CLI Mininetu:
```
link s1 s4 down
link s1 s4 up
exit
```

## Pomiar dynamic

T1:
```bash
ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu_dynamic.log
```

T2:
```bash
sudo mn -c
sudo python3 traffic.py --duration 180 --label dynamic
```

Po „Gotowe”: Ctrl+C w T1.

## Pomiar static

T1:
```bash
ROUTING_MODE=static ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu_static.log
```

T2:
```bash
sudo mn -c
sudo python3 traffic.py --duration 180 --label static
```

Po „Gotowe”: Ctrl+C w T1.

## Analiza

T3:
```bash
sudo chown -R $USER logs
python3 analyze.py
```

Wyniki: `results/`

## Problemy
```bash
sudo mn -c                    # stara sieć Mininetu
sudo fuser -k 6633/tcp        # port kontrolera zajęty
sudo chown -R $USER logs      # Permission denied przy logach
git pull                      # unrecognized arguments
```
