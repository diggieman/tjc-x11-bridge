# tjc-x11-bridge

 ![Screenshot](/imgs/image.jpg) 
 
Streams an X11 framebuffer (`Xvfb`) to a **TJC4827X243_011C** UART display over `/dev/ttyS1` at 921600 baud using tiled `ColPic` updates, and injects raw touch events back into X11 via XTEST.

 ![Anim](/imgs/anim.gif)

## Do I need TigerVNC?

**No.** `Xvfb` already renders to a memory-mapped XWD file in RAM (`/dev/shm/xvfb/Xvfb_screen0`), which this bridge reads directly with zero-copy `mmap` and pushes to the display over UART. You only need a VNC server (like TigerVNC or x11vnc) if *you* separately want to remote-view `:99` from a PC.

## 1. Display Firmware (1-page `.tft`, flashed once)

Create a project in **USART HMI** targeting **`TJC4827X243_011C`** (landscape `480×272` default; or portrait `272×480` if you update `config.yaml`):

1. **`Program.s`**:
   ```text
   baud=115200
   dim=100
   recmod=0
   sendxy=1
   printh 00 00 00 ff ff ff 88 ff ff ff
   page 0
   ```
2. **`page0`**: tile the top `480×240` with 8 square **`ColPic`** widgets named `cp0` .. `cp7` (`4×2` grid of `120×120` each, row-major), each with `buffsize=12000`.
   Optionally add a native bottom bar in the remaining `480×32` strip (`y = 240..271`, requires 1 small font such as 16 px):

   | Role | Type | `objname` | `x, y, w, h` | Notes |
   |---|---|---|---|---|
   | Clock | Text | `t_clock` | `8, 244, 80, 24` | Updated every minute by the bridge |
   | Status / IP *(opt.)* | Text | `t_info` | `96, 244, 180, 24` | Set `info_obj: t_info` in `config.yaml` |
   | Brightness | Slider | `h_dim` | `290, 246, 176, 20` | `minval=10`, `maxval=100`, `val=100`; Touch Move & Release: `dim=h_dim.val` |

   Touches with `y >= 240` are filtered out by `bottom_bar.touch_max_y` so dragging the slider does not click inside X11.
3. Compile to `firmware/n4_framebuffer_horizontal.tft` *(both the USART HMI source `firmware/n4_framebuffer_horizontal.HMI` and compiled `firmware/n4_framebuffer_horizontal.tft` are included)*.

## 2. Flashing the Display

### Option A: `flash.sh` (recommended)

Automatically stops `tjc-x11-bridge` / `n4ui` / `display`, picks a Python with `pyserial` (`./venv`, `~/n4ui/venv`, `~/display_firmware/venv`, or `python3`), resets the panel, and flashes via `tools/Nexus.py` at `921600` baud (falling back to `115200`):

```bash
./flash.sh firmware/n4_framebuffer_horizontal.tft
# optional flags:
./flash.sh firmware/n4_framebuffer_horizontal.tft --port /dev/ttyS1 --python ~/n4ui/venv/bin/python
```

### Option B: Manual `Nexus.py`

```bash
sudo systemctl stop tjc-x11-bridge n4ui display 2>/dev/null || true
~/n4ui/venv/bin/python tools/Nexus.py -i firmware/n4_framebuffer_horizontal.tft -p /dev/ttyS1 -c 115200 -u 921600
```

*(If `921600` fails, retry with `-u 115200`.)*

### Option C: microSD recovery

Copy `firmware/n4_framebuffer_horizontal.tft` as the only `.tft` file onto a FAT32 microSD card (≤ 32 GB), insert into the slot on the back of the display, power on until `Update Succeeded`, power off, and remove the card.

## 3. Host Setup

```bash
sudo apt install xvfb python3-venv
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

Edit `config.yaml` if your resolution, tile grid, or serial port differs.

## 4. Run

Start `Xvfb`:
```bash
mkdir -p /dev/shm/xvfb
Xvfb :99 -screen 0 480x240x24 -fbdir /dev/shm/xvfb -nolisten tcp
```

Start the bridge:
```bash
./venv/bin/python -m bridge --config config.yaml
```

Launch any X11 app (e.g., KlipperScreen) against `:99`:
```bash
DISPLAY=:99 GDK_BACKEND=x11 ~/.KlipperScreen-env/bin/python ~/KlipperScreen/screen.py
```

### KlipperScreen tips & systemd auto-start

Add to `~/printer_data/config/KlipperScreen.conf` for a better fit at `480×240`:
```ini
[main]
font_size: small
```

Install the unit templates and override KIAUH's `KlipperScreen.service` to use `Xvfb :99`:
```bash
sudo cp systemd/xvfb-tjc.service systemd/tjc-x11-bridge.service /etc/systemd/system/
sudo systemctl edit KlipperScreen
```
Paste:
```ini
[Unit]
After=xvfb-tjc.service
Requires=xvfb-tjc.service

[Service]
Environment=DISPLAY=:99
Environment=GDK_BACKEND=x11
ExecStart=
ExecStart=/home/mks/.KlipperScreen-env/bin/python /home/mks/KlipperScreen/screen.py
```
Then enable:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now xvfb-tjc tjc-x11-bridge KlipperScreen
```

## 5. Testing without X11 (local venv)

Generate a test XWD framebuffer (uses only stdlib + Pillow, no X11 needed):

```bash
# static 480x240 4x2 tile pattern
./venv/bin/python test_fb.py --out /tmp/test.xwd

# or live clock + moving bar
./venv/bin/python test_fb.py --out /tmp/test.xwd --animate --interval 1.0
```

In another terminal, run the bridge against it without editing `config.yaml`:

```bash
./venv/bin/python -m bridge --config config.yaml --fb /tmp/test.xwd -v
```

## Credits

- Reuses `tjc.py` and `colpic.py` from [gabgabe/n4ui](https://github.com/gabgabe/n4ui) (GPL-3.0).
- Bundles `tools/Nexus.py` by Max Zuidberg (MPL-2.0) for UART `.tft` flashing.
