# SSP – Dynamiczny routing zależny od obciążenia łączy

Kontroler SDN (Ryu, OpenFlow 1.3) wybierający ścieżki na podstawie aktualnego obciążenia łączy
oraz topologia testowa w Mininecie.

## Co jest zrobione

- `links.json` – konfiguracja topologii: 7 switchy, 6 hostów, łącza z przepustowościami (10/15/20 Mb/s).
- `topo.py` – topologia Mininet budowana z `links.json` (łącza TCLink z limitem pasma i opóźnieniem 2 ms).
- `draw_topology.py` – rysuje topologię z `links.json` do `docs/topology.png`.
- `controller.py` – aplikacja Ryu:
  - wykrywanie topologii przez LLDP i reakcja na `PortStatus` przy awarii łącza,
  - pomiar obciążenia łączy ze statystyk portów oraz prędkości flowów (co 2 s),
  - osobna ścieżka dla każdego flowu IP (adresy, protokół i porty UDP/TCP),
  - wagi łączy zależne od wolnego pasma i Dijkstra dla nowych przepływów,
  - przełączanie flowu po przekroczeniu 80% zajętości, z celem zejścia poniżej 70%,
  - przenoszenie flowów z zerwanej ścieżki oraz ochrona przed flappingiem,
  - proxy ARP i flood tylko na porty hostów,
  - tryb statyczny (najkrótsza ścieżka po liczbie skoków) do porównania.
- `traffic.py` – stawia sieć z `topo.py` i generuje ruch UDP iperfem: ruch tła każdy-z-każdym
  oraz losowe bursty z `h1`.
- `analyze.py` – analiza logów iperfa i kontrolera, porównanie trybu `static` z `dynamic`.
- `INSTRUKCJA.md` – krok po kroku: instalacja, demo, awaria łącza, pomiary i analiza.
- `results/` – wyniki pomiaru static vs dynamic (tabela i wykresy).

## Topologia

![Topologia](docs/topology.png)

Sieć składa się z 7 switchy OpenFlow (kwadraty `s1`–`s7`) i 6 hostów (kółka `h1`–`h6`, adresy `10.0.0.1`–`10.0.0.6`).
Między `s1` a `s7` są trzy rozłączne ścieżki o różnej przepustowości:

- górna `s1-s2-s3-s7` – 10 Mb/s,
- środkowa `s1-s4-s7` – 20 Mb/s (najkrótsza, domyślnie wybierana przy pustej sieci),
- dolna `s1-s5-s6-s7` – 15 Mb/s,

oraz łącza poprzeczne `s2-s4` i `s4-s6` (10 Mb/s). Grubość linii na rysunku odpowiada przepustowości łącza.
Hosty są podłączone do `s1` (`h1`, `h2`), `s7` (`h3`, `h4`), `s3` (`h5`) i `s5` (`h6`).
Łącza host–switch (linie przerywane) mają 100 Mb/s, żeby wąskim gardłem był rdzeń sieci.

Topologia jest opisana w `links.json`, a `topo.py` tworzy z niej sieć w Mininecie: w klasie `Topo`
dodaje switche (`addSwitch`), hosty (`addHost`) i łącza (`addLink` z parametrami `bw` i `delay`),
a następnie łączy sieć ze zdalnym kontrolerem (`RemoteController`). Rysunek generuje `draw_topology.py`.

### Ruch w sieci

Ruch generuje `traffic.py` (UDP, iperf2):

- **tło** – każdy host wysyła do każdego innego stały strumień 0,5 Mb/s (30 strumieni, razem 15 Mb/s),
- **bursty** – `h1` co 2–5 s wysyła nowy flow do losowego hosta: 2–6 Mb/s przez 10–30 s.
  Kilka burstów trwa naraz, więc łącza na trasie `h1` przekraczają próg 80% i kontroler musi przenosić flowy.

Bursty są losowane ze stałym seedem (`--seed 42`), więc pomiary static i dynamic dostają ten sam scenariusz.

## Narzędzia

| Narzędzie | Do czego | Dlaczego |
|---|---|---|
| Mininet | emulacja sieci (switche, hosty, łącza) | standard w ćwiczeniach SDN, cała sieć na jednej maszynie; `TCLink` (tc) ogranicza pasmo i dodaje opóźnienie łączy |
| Open vSwitch | switche w Mininecie | obsługuje OpenFlow 1.3 i zgłasza `PortStatus` przy awarii łącza |
| Ryu 4.34 + eventlet 0.30.2 | kontroler SDN | kontroler w Pythonie, prosty model zdarzeń i gotowe wykrywanie topologii (`ryu.topology`, LLDP); 4.34 to ostatnie wydanie Ryu, a nowsze wersje eventlet są z nim niekompatybilne |
| OpenFlow 1.3 | protokół kontroler–switch | statystyki portów i flowów (`OFPPortStatsRequest`, `OFPFlowStatsRequest`) potrzebne do pomiaru obciążenia |
| networkx | graf topologii, Dijkstra | gotowe algorytmy grafowe z wagami, nie trzeba pisać własnego Dijkstry |
| iperf2 | generowanie ruchu UDP i pomiar | wielu klientów naraz na jednym porcie (szczegóły niżej) |
| matplotlib | wykresy wyników i rysunek topologii | standardowa biblioteka do wykresów w Pythonie |

**Dlaczego iperf2, a nie iperf3.** iperf3 obsługuje tylko jednego klienta naraz na porcie – drugi klient
w trakcie testu dostaje „server is busy” i jest odrzucany. U nas to by nie przeszło:

- bursty z `h1` lecą na jeden port (5100) każdego hosta, a często 2–3 bursty idą naraz do tego samego odbiorcy,
- ruch każdy-z-każdym wymagałby osobnego serwera iperf3 na każdą parę oraz puli portów na bursty
  i pilnowania, który jest wolny.

iperf2 przyjmuje wielu klientów naraz na jednym porcie, także po UDP. Dodatkowo jest od razu w Mininecie
(komenda `iperf h1 h3` w CLI to iperf2) i ma wyjście CSV (`-y C`) z raportem co sekundę: przepustowość,
jitter i straty dla każdej sesji, co łatwo wczytać w `analyze.py`.

Koszt: przy wielu klientach na jednym porcie iperf2 tworzy artefakty – wiersze sumaryczne, sesje-zombie
po zgubionym FIN i wsteczne raporty. `analyze.py` je odfiltrowuje (wiersz „Pominięte wiersze iperfa” w wynikach).

## Uruchomienie

Instalacja (Ubuntu):

```bash
sudo apt install mininet openvswitch-switch iperf python3-networkx python3-matplotlib
pip3 install ryu==4.34 eventlet==0.30.2
mkdir -p logs && sudo chown -R $USER logs
```

Pomiar – kontroler w pierwszym terminalu, ruch w drugim. `traffic.py` sam stawia sieć, więc `topo.py`
nie jest wtedy potrzebne. Log kontrolera musi trafić do `logs/ryu_<label>.log`, bo z niego
`analyze.py` liczy reroute'y.

```bash
# T1 – kontroler (dynamic)
ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu_dynamic.log
# T2 – sieć i ruch przez 180 s
sudo mn -c
sudo python3 traffic.py --duration 180 --label dynamic

# T1 – kontroler (static)
ROUTING_MODE=static ryu-manager --observe-links --ofp-tcp-listen-port 6633 controller.py 2>&1 | tee logs/ryu_static.log
# T2
sudo mn -c
sudo python3 traffic.py --duration 180 --label static

# analiza obu pomiarów -> results/
sudo chown -R $USER logs
python3 analyze.py
```

Inne tryby `traffic.py`:

```bash
sudo python3 traffic.py         # ruch bez limitu czasu, Ctrl+C kończy
sudo python3 traffic.py --cli   # ruch + CLI Mininetu, np. do awarii łącza: link s1 s4 down / link s1 s4 up
```

Sama topologia bez ruchu (ręczne testy w CLI): `sudo python3 topo.py`.
Rysunek topologii: `python3 draw_topology.py`. Szczegóły i typowe problemy: [`INSTRUKCJA.md`](INSTRUKCJA.md).

## Wyniki

Pomiar static i dynamic, po 182 s, ten sam scenariusz ruchu (54 bursty). Pełna tabela: `results/summary.txt`.

| | static | dynamic |
|---|---:|---:|
| Śr. łączna przepustowość [Mb/s] | 33,84 | 48,02 |
| Min. łączna przepustowość [Mb/s] | 14,35 | 27,69 |
| Straty – ruch tła [%] | 3,75 | 3,48 |
| Straty – bursty [%] | 50,32 | 19,64 |
| Ruch burstów, który dotarł [%] | 49,7 | 80,4 |
| Dostarczenie burstu – mediana [%] | 72,9 | 89,5 |
| Śr. jitter [ms] | 1,094 | 4,380 |
| Reroute'y | 0 | 25 |

W trybie statycznym flowy z `h1` do `h3`/`h4` zawsze idą środkową ścieżką `s1-s4-s7`, która przy kilku
burstach naraz się zapycha – ok. 40% burstów nie dociera wcale. Tryb dynamiczny przenosi flowy z przeciążonych
łączy na inne ścieżki (25 reroute'ów) i dostarcza 80% ruchu burstów zamiast 50%. Kosztem jest wyższy
średni jitter (4,4 ms zamiast 1,1 ms).

![Przepustowość](results/throughput.png)

![Dostarczenie burstów](results/burst_delivery.png)

![CDF dostarczenia burstów](results/burst_delivery_cdf.png)

## Literatura

1. **N. L. M. van Adrichem, C. Doerr, F. A. Kuipers, „OpenNetMon: Network monitoring in OpenFlow Software-Defined Networks”**, IEEE/IFIP NOMS, 2014.
   [PDF](https://www.cyber-threat-intelligence.com/publications/NOMS2014-OpenNetMon.pdf)
   Opisuje moduł kontrolera (POX) do monitorowania sieci OpenFlow: zbieranie statystyk portów i przepływów
   oraz liczenie na ich podstawie przepustowości, opóźnień i strat pakietów dla każdego przepływu.
   Częstotliwość odpytywania switchy jest dobierana adaptacyjnie, żeby nie obciążać kontrolera i sieci.

2. **N. Aqila, „Comparative Analysis of Shortest Path and Load Balancing Algorithms in Software-Defined Networking Using Ryu Controller and Mininet”**, Jurnal JTIK, vol. 10, nr 4, 2026.
   [link](https://www.researchgate.net/publication/416612553_Comparative_Analysis_of_Shortest_Path_and_Load_Balancing_Algorithms_in_Software-Defined_Networking_Using_Ryu_Controller_and_Mininet)
   Praca w tym samym środowisku co nasz projekt (Ryu + Mininet). Porównuje routing najkrótszą ścieżką
   z równoważeniem obciążenia (Round Robin) na tej samej topologii, mierząc przepustowość iperfem.
   Najkrótsza ścieżka korzysta z jednej dominującej trasy (6,46 Gbit/s łącznie), a równoważenie obciążenia
   rozkłada ruch na kilka ścieżek i osiąga 9,65 Gbit/s.

3. **Z. Shu i in., „Traffic Engineering in Software-Defined Networking: Measurement and Management”**, IEEE Access, vol. 4, 2016.
   [link](https://www.researchgate.net/publication/304365495_Traffic_engineering_in_software-defined_networking_Measurement_and_management)
   Przegląd inżynierii ruchu w SDN, która dzieli się na pomiar ruchu i zarządzanie ruchem.
   Część pomiarowa obejmuje pomiar parametrów sieci oraz analizę i predykcję ruchu, a część zarządzająca –
   równoważenie obciążenia, szeregowanie z gwarancją QoS i zarządzanie ruchem w sieciach hybrydowych IP/SDN.

4. **M. Majdoub, A. El Kamel, H. Youssef, „Routing Optimization in SDN using Scalable Load Prediction”**, GIIS, 2019.
   [link](https://www.researchgate.net/publication/340229620_Routing_Optimization_in_SDN_using_Scalable_Load_Prediction)
   Routing w SDN oparty na przewidywaniu przyszłego wolnego pasma siecią neuronową (MLP), liczonym dla całych
   ścieżek zamiast pojedynczych łączy, co poprawia skalowalność w dużych sieciach. Przewidziane wartości trafiają
   do algorytmu Dijkstry jako metryka odwrotna do dostępnego pasma – podobnie jak wagi w naszym kontrolerze.

### Dodatkowe

5. **Open Networking Foundation, „OpenFlow Switch Specification, Version 1.3.0”**, 2012.
   [PDF](https://opennetworking.org/wp-content/uploads/2014/10/openflow-spec-v1.3.0.pdf)
   Oficjalna specyfikacja protokołu OpenFlow 1.3, którego używa nasz kontroler. Opisuje tablice przepływów,
   pola dopasowania i priorytety reguł oraz budowę komunikatów, m.in. Packet-In, Packet-Out i statystyk portów
   (OFPPortStatsRequest/Reply).

6. **Dokumentacja Ryu** – [ryu.readthedocs.io](https://ryu.readthedocs.io/en/latest/)
   Dokumentacja kontrolera Ryu: tworzenie aplikacji, obsługa zdarzeń OpenFlow, API do wykrywania topologii
   (`ryu.topology`) oraz przykładowe aplikacje.
