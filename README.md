# ESP32 Wi-Fi Person Location (CSI, 5 boards)

Find **where people are standing in a room using only Wi-Fi signals**, with no camera and no other sensor.
Five ESP32 boards talk to each other over Wi-Fi. When a person stands between them, the person changes
the Wi-Fi channel (the **CSI, Channel State Information**). A laptop learns how each box of the floor
changes the signal and then shows, live, **how many people there are and which box each one is in**.

This is the upgraded version of my earlier project
[esp32-wifi-motion](https://github.com/DHRUV3605/esp32-wifi-motion), which only detected *that* something moved.
This version finds the **location of up to 2 people at the same time**. The next goal is more people.

It took about **6 days of office-hours work** to build and test.

![Board layout](docs/images/layout.png)

---

## What it does

| | |
|---|---|
| Boards | 5 x ESP32 (A, B, C, D at the corners, E in the centre) |
| Room used for testing | 5 ft x 7 ft |
| Grid | 2 x 3 = 6 boxes (any grid can be set in `server.py`) |
| People | up to 2 at once (3 can be switched on with `MAX_PEOPLE = 3`) |
| Links | 10 links, each heard from both ends = 20 ways |
| Decisions | about 6 per second, from the last 2.5 s of signal |
| Website | live map, guided training with spoken instructions, testing mode with a score |

---

## Theory

![Signal pipeline](docs/images/pipeline.png)

### 1. Every board is both a sender and a receiver

All five boards send Wi-Fi packets and listen to the other four (`firmware/main/main.c`). Every board
broadcasts a tiny **ESP-NOW** packet every 20 ms, at an OFDM rate (HT20, MCS0) because CSI needs one.
Each board has a fixed MAC address, so a receiver knows which board sent each packet.
So every pair of boards forms a **link**, and every link is measured from both ends. With 5 boards there are 10 links:

* 4 sides: A-B, B-C, C-D, D-A
* 2 diagonals: A-C, B-D
* 4 spokes to the centre board: A-E, B-E, C-E, D-E

That is 20 "ways" (receiver, sender). The centre board E adds short paths through the middle of the room,
so a person in a middle box changes a different set of links than a person near a wall.
A person's body absorbs and reflects Wi-Fi, so each box leaves its own **fingerprint** across the 20 ways.

### 2. CSI amplitude on each board (`firmware/main/link.c`)

For each packet the ESP32 gives the CSI: one complex number (real, imaginary) per subcarrier.

* Only subcarriers **2 to 26 and 38 to 63** carry a signal, so **51 subcarriers** are used.
* For each one the board takes the **amplitude** `sqrt(real² + imag²)`. The amplitude does not change with the
  random phase of each packet, so it is stable.
* The amplitudes are **scaled so their mean is 1**. This removes the receiver's own automatic gain, which
  would otherwise look like movement.
* A slow running mean of every subcarrier is kept (factor 0.05). The difference from that mean, squared,
  is the **motion energy**: still air gives almost zero, a moving person gives a lot.

### 3. 8 frequency bands

The 51 subcarriers are grouped into **8 bands**, 4 below the centre of the channel and 4 above it.
Different frequencies fade differently around a body, so bands carry more information than one number.
Every 200 ms each board sends one **UDP** report to the laptop (`firmware/main/report.c`), with this for
each of the other four boards:

* the number of packets heard,
* the **level** of each band in dB: `mean RSSI + 20·log10(mean band amplitude)`,
* the **motion** of each band: `1000·sqrt(mean squared change)`, in 0.1 % steps.

The first 50 packets are skipped while the mean settles. The onboard LED (GPIO 2) also lights for 0.7 s when
the smoothed motion is above twice the quiet level, learnt from the next 250 packets. The LED only shows that
something moved; the laptop works out where.

### 4. Compare with the empty room (`website/server.py`)

The laptop keeps the last **2.5 seconds** of reports for every way and averages them, weighting each report
by its packet count. Then it compares them with an **empty-room recording**:

* extra motion energy: `energy / empty energy - 1`
* level lost: `empty dB - dB now`

Every way is compared with its own empty room, because no two boards are alike. The two ways of a link
are then averaged. During training each recording is compared with the empty room recorded closest to it
in time, so a room that slowly changes does less harm.

### 5. Features

For each of the 10 links, 18 numbers are made:

* `log(1 + energy)` of the 8 bands, and of their mean (9 numbers),
* the level lost in the 8 bands, and its mean, clipped and scaled (9 numbers).

So every 2.5 s window becomes **180 features**.

### 6. Classifier: Linear Discriminant Analysis (LDA)

Every possible answer is a **case**. With 6 boxes and up to 2 people there are **21 cases**:
6 single boxes + 15 pairs of boxes.

LDA learns one centre per case and one shared spread for all cases (with a little shrinkage to keep it
stable). It is small, fast, needs little data and runs live on a laptop with only `numpy`.

The decision is made in two steps: first **how many people** (adding up the chances of all 1-person cases
and all 2-person cases), then **which boxes**. The last 6 answers are averaged so the map does not flicker.
Nothing is shown until the movement is above a threshold learnt from the training.

### 7. Groups are predicted from single people

Recording every pair takes a long time, and the number of groups grows very fast with more people. So the
model **predicts a group by adding up the effects of single people**: the change for "box 1 + box 4" is made
from a recording of box 1 plus a recording of box 4. Once real pair recordings exist, half of the examples
of that pair come from the real recordings. Small random changes (a person moving more or less, slow drift
of the room) are added so the model does not learn one exact recording by heart.

This idea is the key to scaling to **more people**: with 3 people there are 20 more cases on a 6-box grid,
but they can be predicted from the single-person recordings first.

### 8. Before training

Even before training, the website shows a rough guess: the box closest to the links that are disturbed most.

---

## Training and testing

The website guides training and reads the instructions aloud, so nobody has to look at the screen.

1. **Empty room**: everybody leaves the square and keeps still (8 s).
2. **One person**: every box is recorded 3 times. Walk to the box in 5 s, keep moving for 8 s (about 4 min).
3. **Two people**: every pair is recorded 2 times (about 7 min).

A recording is not saved if a board is not reporting, two boards cannot hear each other, or the movement
was too small, and it is tried again.

**Leave-one-out accuracy.** After training, the server leaves out one recording at a time, trains on the
rest and tests on the one left out. This gives an honest accuracy for every box and every pair, shown on the
buttons of the website.

**Testing mode.** Press *Start testing*, then *Go*, walk to your box (3 s) and keep moving (8 s). The website
shows the answer it gave most often, you tick the box or boxes you were really in, and at the end you get a
score: exactly right, number of people right, and boxes found. You can also tick *Learn from my answer* to add
the test to the training.

---

## Results

### Leave-one-out, 5 boards, 2 x 3 grid (55 recordings)

![Leave-one-out accuracy](docs/images/accuracy_leave_one_out.png)

| | Accuracy |
|---|---|
| One person (6 boxes) | **90 %** |
| Two people (15 pairs) | **91 %** |
| Best cases | 1+2, 1+4, 1+5, 3+4, 5+6: 100 % |
| Weakest cases | box 4: 65 %, pair 2+4: 70 % |

Per case numbers are in [`results/leave_one_out_5boards_2x3.json`](results/leave_one_out_5boards_2x3.json).

### Live tests, 5 boards, 2 x 3 grid, two people

| Test | Real boxes | Website answer | |
|---|---|---|---|
| 1 | 4 + 6 | 4 + 6 | ✓ |
| 2 | 2 + 6 | 4 + 6 | ✗ (one box right) |

1 of 2 tests exactly right, the number of people right in 2 of 2, and 3 of 4 boxes found
([`results/test_results_5boards_2x3.json`](results/test_results_5boards_2x3.json)).
(The results file counts boxes from 0, the website from 1.)

### Earlier version, 4 boards (no centre board)

| Grid | Tests | Exactly right | Boxes found |
|---|---|---|---|
| 3 x 3 | 3 | 3 of 3 | 6 of 6 |
| 2 x 3 | 6 | 0 of 6 | 6 of 12 |

With only the 4 corner boards, the 2 x 3 grid often mixed up neighbouring boxes. Board E in the centre
adds 4 more links through the middle of the room, and with it the 2 x 3 grid reaches about 90 % in
leave-one-out testing.
Files: [`results/four_boards/`](results/four_boards/).

### Can it reach 100 %?

The numbers above come from one training session of about 40 minutes and only a few live tests.
I expect accuracy to keep going up with proper training and with more rounds of it (more recordings of
every box and pair, a fresh empty-room recording, and adding corrected tests with *Learn from my answer*).
With proper training, repeated many more times, I believe it **can go up to 100 %**. That is my goal for the next versions,
together with more people.

---

## Repository layout

```
firmware/              ESP-IDF project, the same firmware on all 5 boards
  CMakeLists.txt
  main/
    CMakeLists.txt
    app_conf.example.h   copy to app_conf.h: board id, Wi-Fi, laptop IP
    main.c               Wi-Fi, ESP-NOW sending, CSI callback
    link.c / link.h      CSI amplitude, 8 bands, motion energy, LED
    report.c / report.h  UDP report to the laptop every 200 ms
website/
  server.py            receives reports, training, LDA, live location
  testing.py           testing mode and score
  index.html           live map and controls
  requirements.txt
results/               test results and leave-one-out accuracy
docs/images/           pictures used in this README
```

## How to run

**Firmware** (ESP-IDF, ESP32):

1. Copy `firmware/main/app_conf.example.h` to `firmware/main/app_conf.h`.
2. Set `NODE_ID` (0 = A, 1 = B, 2 = C, 3 = D, 4 = E), your Wi-Fi name and password, and the laptop's IP.
3. Build and flash each board with its own `NODE_ID`:
   ```
   cd firmware
   idf.py set-target esp32
   idf.py build flash monitor
   ```
4. Place A, B, C, D at the corners of the room and E in the centre.

**Website** (on the laptop, same Wi-Fi network):

```
cd website
python -m pip install -r requirements.txt
python server.py
```

Open http://localhost:8000. The server window prints the address that `SERVER_URL` in `app_conf.h` must use.
Room size, grid and number of people are set at the top of `server.py` (`WIDTH_FT`, `DEPTH_FT`, `COLS`,
`ROWS`, `MAX_PEOPLE`, `LAYOUT`).

## Next steps

* Find the location of **more than 2 people**.
* More and repeated training to push accuracy toward 100 %.
* Bigger rooms and finer grids.

## Author

Dhruv Patel, B.Tech ECE, Nirma University
