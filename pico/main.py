import machine
import time
import network
import ntptime
import _thread
from machine import Pin, I2C

# =====================================================
# CONFIGURATION - EDIT THESE VALUES
# =====================================================

WIFI_SSID = "YOUR_WIFI_NAME"
WIFI_PASSWORD = "YOUR_WIFI_PASSWORD"

API_BASE_URL = "http://66.116.251.98:8014/api"
DEVICE_API_KEY = "REPLACE_WITH_KSHIPRA_SARA_DEVICE_KEY"
DEVICE_ID = "pico-w-kshipra-sara-01"

SYNC_INTERVAL = 60       # Check server every 60 seconds
IST_OFFSET = 19800       # UTC + 5:30

SCHEDULE_FILE = "schedule.csv"

# Manual GP9 button: duration per relay (Relays 2-4)
MANUAL_RELAY_SECONDS = 2

# Relay GPIO pins: R1..R4 (Relay 1 = Master, Relays 2-4 = Sequential)
RELAY_PINS = [2, 3, 4, 5]

# All 4 relays are active LOW
BUTTON_PIN = 9
RTC_ADDRESS = 0x68
OLED_ADDRESS = 0x3C

# =====================================================
# INITIALIZE RELAYS FIRST - ALL OFF
# =====================================================

relays = []

for gpio in RELAY_PINS:
    relay = Pin(gpio, Pin.OUT)
    relay.value(1)
    relays.append(relay)


def relay_on(index):
    relays[index].value(0)


def relay_off(index):
    relays[index].value(1)


def all_relays_off():
    for i in range(len(RELAY_PINS)):
        relay_off(i)


# =====================================================
# BUTTON
# =====================================================

button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)

# =====================================================
# I2C AND DS3231
# =====================================================

i2c = I2C(0, sda=Pin(0), scl=Pin(1), freq=100000)

devices = i2c.scan()
print("I2C devices:", [hex(x) for x in devices])

rtc_available = RTC_ADDRESS in devices
if not rtc_available:
    print("ERROR: DS3231 not detected. Relay manual operation remains available.")

oled = None
if OLED_ADDRESS in devices:
    try:
        from ssd1306 import SSD1306_I2C
        oled = SSD1306_I2C(128, 64, i2c, addr=OLED_ADDRESS)
        oled.fill(0)
        oled.text("KSHIPRA SARA", 16, 0)
        oled.text("NAVI MUMBAI", 20, 10)
        oled.hline(0, 20, 128, 1)
        oled.text("Starting...", 20, 36)
        oled.show()
        print("OLED 128x64 initialized.")
    except Exception as exc:
        print("OLED init error:", exc)
        oled = None
else:
    print("OLED not detected on I2C; continuing without display.")


def dec_to_bcd(value):
    return ((value // 10) << 4) | (value % 10)


def bcd_to_dec(value):
    return ((value >> 4) * 10) + (value & 0x0F)


DAYS = {
    1: "Sunday",
    2: "Monday",
    3: "Tuesday",
    4: "Wednesday",
    5: "Thursday",
    6: "Friday",
    7: "Saturday"
}

DAY_NUMBERS = {
    "sunday": 1,
    "monday": 2,
    "tuesday": 3,
    "wednesday": 4,
    "thursday": 5,
    "friday": 6,
    "saturday": 7
}


def read_rtc():
    if not rtc_available:
        raise OSError("DS3231 is not available")

    data = i2c.readfrom_mem(RTC_ADDRESS, 0x00, 7)

    second = bcd_to_dec(data[0] & 0x7F)
    minute = bcd_to_dec(data[1] & 0x7F)

    # Supports both 12-hour and 24-hour DS3231 formats.
    if data[2] & 0x40:
        hour = bcd_to_dec(data[2] & 0x1F)
        is_pm = bool(data[2] & 0x20)
        if is_pm and hour != 12:
            hour += 12
        elif not is_pm and hour == 12:
            hour = 0
    else:
        hour = bcd_to_dec(data[2] & 0x3F)

    weekday = data[3] & 0x07
    day = bcd_to_dec(data[4] & 0x3F)
    month = bcd_to_dec(data[5] & 0x1F)
    year = 2000 + bcd_to_dec(data[6])

    return year, month, day, weekday, hour, minute, second


def write_rtc(year, month, day, weekday, hour, minute, second):
    if not rtc_available:
        return

    values = bytearray([
        dec_to_bcd(second),
        dec_to_bcd(minute),
        dec_to_bcd(hour),
        weekday,
        dec_to_bcd(day),
        dec_to_bcd(month),
        dec_to_bcd(year % 100)
    ])
    i2c.writeto_mem(RTC_ADDRESS, 0x00, values)
    try:
        # Ensure battery oscillator stays enabled (EOSC=0) and clear OSF flag
        ctrl = i2c.readfrom_mem(RTC_ADDRESS, 0x0E, 1)[0]
        if ctrl & 0x80:
            i2c.writeto_mem(RTC_ADDRESS, 0x0E, bytearray([ctrl & 0x7F]))
        stat = i2c.readfrom_mem(RTC_ADDRESS, 0x0F, 1)[0]
        if stat & 0x80:
            i2c.writeto_mem(RTC_ADDRESS, 0x0F, bytearray([stat & 0x7F]))
    except Exception:
        pass


def display_rtc():
    try:
        y, m, d, wd, h, mi, s = read_rtc()
        print("{:02d}-{:02d}-{:04d} | {} | {:02d}:{:02d}:{:02d}".format(
            d, m, y, DAYS.get(wd, "Unknown"), h, mi, s
        ))
    except Exception as exc:
        print("RTC read error:", exc)


# =====================================================
# SHARED WI-FI INTERFACE
# =====================================================

wifi_configured = bool(
    WIFI_SSID and WIFI_SSID != "YOUR_WIFI_NAME"
    and WIFI_PASSWORD and WIFI_PASSWORD != "YOUR_WIFI_PASSWORD"
)

wlan = network.WLAN(network.STA_IF)
if wifi_configured:
    wlan.active(True)
    try:
        # Disable Wi-Fi power saving on CYW43 to prevent sleep packet drops and ETIMEDOUT
        wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
    except Exception:
        pass
else:
    print("Wi-Fi credentials not configured; offline mode only.")

ntp_sync_pending = False
ntp_synced_once = False
pico_sync = None


def network_worker():
    """Background worker on Core 1: manages Wi-Fi, NTP sync, and server schedule sync."""
    global ntp_sync_pending, ntp_synced_once

    ntptime.host = "pool.ntp.org"
    last_ntp_sync = None
    last_ntp_attempt = None
    last_schedule_sync = None
    connection_attempt_started = False
    sync_failures = 0

    try:
        wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
    except Exception:
        pass

    while True:
        try:
            if not wlan.isconnected():
                if not connection_attempt_started:
                    print("Connecting Pico W to Wi-Fi...")
                    try:
                        wlan.connect(WIFI_SSID, WIFI_PASSWORD)
                    except Exception as exc:
                        print("Wi-Fi connect request:", exc)
                    connection_attempt_started = True

                wait_count = 0
                while not wlan.isconnected() and wait_count < 10:
                    time.sleep(1)
                    wait_count += 1

                if not wlan.isconnected():
                    print("Wi-Fi unavailable; continuing with DS3231/local CSV.")
                    connection_attempt_started = False
                    time.sleep(15)
                    continue

            if connection_attempt_started:
                connection_attempt_started = False
                try:
                    wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
                except Exception:
                    pass
                print("Wi-Fi connected! Network details:", wlan.ifconfig())

            now = time.ticks_ms()

            # 1. Sync schedule and send heartbeat to VPS first (also supplies IST time fallback)
            ran_schedule_sync = False
            if pico_sync is not None:
                schedule_due = (
                    last_schedule_sync is None
                    or time.ticks_diff(now, last_schedule_sync) >= (SYNC_INTERVAL * 1000)
                )
                if schedule_due:
                    ran_schedule_sync = True
                    try:
                        pico_sync.sync_once(wlan)
                        sync_failures = 0
                        last_schedule_sync = time.ticks_ms()
                    except Exception as exc:
                        sync_failures += 1
                        last_schedule_sync = time.ticks_ms()
                        print("Schedule sync error:", exc)
                        if sync_failures >= 2:
                            print("Resetting Wi-Fi after repeated sync errors...")
                            sync_failures = 0
                            try:
                                wlan.disconnect()
                            except Exception:
                                pass
                            try:
                                wlan.active(False)
                                time.sleep(2)
                                wlan.active(True)
                                wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
                            except Exception:
                                pass
                            connection_attempt_started = False
                            last_schedule_sync = None
                            continue
                    # Leave a brief gap before NTP runs on a later loop tick
                    time.sleep(5)

            # 2. Sync DS3231 with NTP every 6 hours (retry every 60s on failure)
            if not ran_schedule_sync:
                ntp_due = (
                    last_ntp_sync is None
                    or time.ticks_diff(now, last_ntp_sync) >= 21600000
                )
                ntp_retry_ready = (
                    last_ntp_attempt is None
                    or time.ticks_diff(now, last_ntp_attempt) >= 60000
                )
                if ntp_due and ntp_retry_ready:
                    last_ntp_attempt = now
                    try:
                        ntptime.settime()
                        ntp_sync_pending = True
                        ntp_synced_once = True
                        last_ntp_sync = time.ticks_ms()
                        print("NTP synchronization successful; DS3231 update pending.")
                        time.sleep(5)
                    except Exception as exc:
                        print("NTP error; retaining DS3231 time (retry in 60s):", exc)

            time.sleep(2)

        except Exception as exc:
            print("Network worker error:", exc)
            if connection_attempt_started:
                connection_attempt_started = False
                try:
                    wlan.config(pm=getattr(network.WLAN, "PM_NONE", 0xa11140))
                except Exception:
                    pass
                print("Wi-Fi connected! Network details:", wlan.ifconfig())
            else:
                connection_attempt_started = False
            time.sleep(10)


def update_rtc_from_ntp():
    try:
        utc_time = time.time()
        ist_time = time.localtime(utc_time + IST_OFFSET)

        year, month, day = ist_time[0], ist_time[1], ist_time[2]
        hour, minute, second = ist_time[3], ist_time[4], ist_time[5]

        # MicroPython weekday: Monday=0..Sunday=6
        # DS3231 weekday: Sunday=1..Saturday=7
        weekday = ((ist_time[6] + 1) % 7) + 1

        write_rtc(year, month, day, weekday, hour, minute, second)
        print("DS3231 updated from NTP using IST.")
    except Exception as exc:
        print("DS3231 NTP update error:", exc)


# =====================================================
# LOAD AND VALIDATE LOCAL CSV
# =====================================================

schedule = []
schedule_version = "-"


def read_schedule_version():
    try:
        with open("schedule.version", "r") as f:
            return f.read().strip() or "-"
    except Exception:
        return "-"


def parse_schedule_text(csv_text):
    parsed = []

    for line_number, line in enumerate(csv_text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue

        if line.lower().replace(" ", "") == "day,starttime,sec":
            continue

        parts = line.split(",")
        if len(parts) != 3:
            raise ValueError("Invalid CSV row {}".format(line_number))

        day_name = parts[0].strip().lower()
        start_time = parts[1].strip()
        seconds_text = parts[2].strip()

        if day_name not in DAY_NUMBERS:
            raise ValueError("Invalid day in CSV row {}".format(line_number))

        time_parts = start_time.split(":")
        if len(time_parts) != 2:
            raise ValueError("Invalid time in CSV row {}".format(line_number))

        hour = int(time_parts[0])
        minute = int(time_parts[1])
        seconds = int(seconds_text)

        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("Invalid time in CSV row {}".format(line_number))
        if not (1 <= seconds <= 86400):
            raise ValueError("Invalid seconds in CSV row {}".format(line_number))

        parsed.append((DAY_NUMBERS[day_name], hour, minute, seconds))

    return parsed


def load_schedule():
    global schedule
    global schedule_version

    try:
        with open(SCHEDULE_FILE, "r") as file:
            csv_text = file.read()

        new_schedule = parse_schedule_text(csv_text)
        schedule = new_schedule
        schedule_version = read_schedule_version()

        print("Loaded schedule entries:", len(schedule))
        for item in schedule:
            print(item)

        return True

    except Exception as exc:
        print("Schedule load failed; retaining current schedule:", exc)
        return False


load_schedule()

# =====================================================
# START UNIFIED BACKGROUND NETWORK WORKER
# =====================================================

if wifi_configured:
    try:
        import pico_sync as _pico_sync
        pico_sync = _pico_sync
        pico_sync.configure(
            api_base=API_BASE_URL,
            api_key=DEVICE_API_KEY,
            device_id=DEVICE_ID,
            poll_seconds=SYNC_INTERVAL
        )
        print("Schedule synchronizer configured.")
    except Exception as exc:
        print("Could not load pico_sync:", exc)

    # Starts single background thread on Core 1 for both NTP & Schedule Sync
    _thread.start_new_thread(network_worker, ())
    print("Background network worker started.")
else:
    print("NTP and online schedule sync disabled; using local DS3231 + CSV.")


# =====================================================
# COMMON RELAY SEQUENCE
# =====================================================

cycle_active = False
current_relay = 0
relay_start_time = 0
active_duration_ms = 0


def start_sequence(duration_seconds, source):
    global cycle_active
    global current_relay
    global relay_start_time
    global active_duration_ms

    if cycle_active or duration_seconds <= 0:
        return False

    all_relays_off()

    active_duration_ms = duration_seconds * 1000

    relay_on(0)       # Master relay 1 ON
    current_relay = 1
    relay_on(1)       # Relay 2 ON

    relay_start_time = time.ticks_ms()
    cycle_active = True

    print("{} sequence started; Relay 1 ON (master), Relays 2-4 ON for {} seconds each.".format(
        source, duration_seconds
    ))
    return True


def process_sequence():
    global cycle_active
    global current_relay
    global relay_start_time

    if not cycle_active:
        return

    now = time.ticks_ms()

    if time.ticks_diff(now, relay_start_time) >= active_duration_ms:
        relay_off(current_relay)
        current_relay += 1

        if current_relay < len(RELAY_PINS):
            relay_on(current_relay)
            relay_start_time = now
            print("Relay {} ON".format(current_relay + 1))
        else:
            relay_off(0)
            all_relays_off()
            cycle_active = False
            print("Sequence completed. All relays OFF.")


# =====================================================
# WEEKLY SCHEDULER
# =====================================================

fired_events = set()
current_schedule_date = None
scheduled_queue = []


def check_schedule(rtc_data):
    global current_schedule_date
    global fired_events
    global scheduled_queue

    year, month, day, weekday, hour, minute, second = rtc_data
    today = (year, month, day)

    if today != current_schedule_date:
        current_schedule_date = today
        fired_events = set()

    for item in schedule:
        scheduled_day, scheduled_hour, scheduled_minute, seconds = item
        event_key = (today, item)

        if event_key in fired_events:
            continue

        if (
            weekday == scheduled_day
            and hour == scheduled_hour
            and minute == scheduled_minute
        ):
            fired_events.add(event_key)
            scheduled_queue.append(seconds)

            print(
                "Scheduled event:",
                DAYS[weekday],
                "{:02d}:{:02d}".format(hour, minute),
                seconds,
                "seconds per relay"
            )


# =====================================================
# MAIN LOOP
# =====================================================

last_button_raw = 1
stable_button_state = 1
last_button_change = time.ticks_ms()

DEBOUNCE_MS = 40
last_rtc_check = time.ticks_ms()
last_display = time.ticks_ms()
last_oled_update = 0
last_rtc_data = None
oled_dirty = True

if rtc_available:
    try:
        last_rtc_data = read_rtc()
    except Exception:
        pass


OLED_STATUS_PAGE_MS = 6000
OLED_SCHED_PAGE_MS = 4000
OLED_SCHED_PER_PAGE = 4
oled_page = 0
last_oled_page_switch = time.ticks_ms()


def update_oled(now_ms):
    global oled, oled_page, last_oled_page_switch
    if oled is None:
        return
    try:
        sorted_sched = sorted(
            schedule,
            key=lambda item: ((item[0] - 2) % 7, item[1], item[2], item[3])
        )
        sched_pages = max(1, (len(sorted_sched) + OLED_SCHED_PER_PAGE - 1) // OLED_SCHED_PER_PAGE)
        total_pages = 1 + sched_pages

        if cycle_active:
            oled_page = 0
            last_oled_page_switch = now_ms
        else:
            if oled_page >= total_pages:
                oled_page = 0
            dwell_ms = OLED_STATUS_PAGE_MS if oled_page == 0 else OLED_SCHED_PAGE_MS
            if time.ticks_diff(now_ms, last_oled_page_switch) >= dwell_ms:
                oled_page = (oled_page + 1) % total_pages
                last_oled_page_switch = now_ms

        oled.fill(0)

        if oled_page == 0:
            oled.text("KSHIPRA SARA", 16, 0)
            oled.hline(0, 10, 128, 1)

            if last_rtc_data is not None:
                y, m, d, wd, h, mi, s = last_rtc_data
                oled.text("{:02d}-{:02d}-{:04d} {}".format(
                    d, m, y, DAYS.get(wd, "   ")[:3]
                ), 0, 14)
                oled.text("Time: {:02d}:{:02d}:{:02d}".format(h, mi, s), 0, 24)
            else:
                oled.text("RTC: Not Found", 0, 14)
                oled.text("Time: --:--:--", 0, 24)

            if cycle_active:
                rem_ms = active_duration_ms - time.ticks_diff(now_ms, relay_start_time)
                rem_s = max(0, (rem_ms + 999) // 1000)
                oled.text("RUN R1+R{} {}s".format(current_relay + 1, rem_s)[:16], 0, 36)
            else:
                oled.text("Relay: IDLE", 0, 36)

            oled.text("Sched: {} active".format(len(schedule)), 0, 46)

            if not wifi_configured:
                wifi_line = "WiFi: OFF"
            elif wlan.isconnected():
                wifi_line = "WiFi: OK   v{}".format(schedule_version)
            else:
                wifi_line = "WiFi: --   v{}".format(schedule_version)
            oled.text(wifi_line[:16], 0, 56)
        else:
            page_num = oled_page
            if sched_pages == 1:
                header = "SCHEDULES ({})".format(len(sorted_sched))
            else:
                header = "SCHEDULES {}/{}".format(page_num, sched_pages)
            oled.text(header[:16], 0, 0)
            oled.hline(0, 10, 128, 1)

            if not sorted_sched:
                oled.text("No schedules", 16, 28)
                oled.text("configured", 24, 40)
            else:
                start = (page_num - 1) * OLED_SCHED_PER_PAGE
                page_items = sorted_sched[start:start + OLED_SCHED_PER_PAGE]
                for idx, item in enumerate(page_items):
                    wd, h, mi, sec = item
                    day_short = DAYS.get(wd, "???")[:3]
                    line = "{} {:02d}:{:02d} {}s".format(day_short, h, mi, sec)
                    oled.text(line[:16], 0, 14 + idx * 12)

        oled.show()
    except Exception as exc:
        print("OLED update error:", exc)


print("Controller started.")
print("Waiting for GP9 button or weekly schedule...")

while True:
    now = time.ticks_ms()

    # Apply NTP updates to DS3231 on main thread safely
    if ntp_sync_pending:
        ntp_sync_pending = False
        update_rtc_from_ntp()
        oled_dirty = True

    # Check for downloaded schedule CSV updates
    if pico_sync is not None:
        try:
            if pico_sync.take_schedule_update():
                if load_schedule():
                    print("New server schedule is now active.")
                    oled_dirty = True
            server_time = pico_sync.take_server_time()
            if server_time is not None and rtc_available:
                rtc_needs_fix = last_rtc_data is None or last_rtc_data[0] < 2024
                if rtc_needs_fix or not ntp_synced_once:
                    y, m, d, wd, h, mi, s = server_time
                    write_rtc(y, m, d, wd, h, mi, s)
                    last_rtc_data = server_time
                    oled_dirty = True
                    print("DS3231 updated from VPS IST time: {:02d}-{:02d}-{:04d} {:02d}:{:02d}:{:02d}".format(
                        d, m, y, h, mi, s
                    ))
        except Exception as exc:
            print("Schedule update notification error:", exc)

    # Read DS3231 and check weekly schedule every 500ms
    if rtc_available and time.ticks_diff(now, last_rtc_check) >= 500:
        last_rtc_check = now
        try:
            last_rtc_data = read_rtc()
            check_schedule(last_rtc_data)
        except Exception as exc:
            print("RTC/scheduler error:", exc)

    # Periodic RTC print every 30s
    if time.ticks_diff(now, last_display) >= 30000:
        last_display = now
        if rtc_available:
            display_rtc()

    # Button debounce
    raw_state = button.value()

    if raw_state != last_button_raw:
        last_button_raw = raw_state
        last_button_change = now

    if time.ticks_diff(now, last_button_change) >= DEBOUNCE_MS:
        if raw_state != stable_button_state:
            stable_button_state = raw_state

            if stable_button_state == 0:
                if not cycle_active and not scheduled_queue:
                    if start_sequence(MANUAL_RELAY_SECONDS, "Manual"):
                        oled_dirty = True
                else:
                    print("Controller busy. Button request ignored.")

    prev_cycle = cycle_active
    prev_relay = current_relay
    process_sequence()
    if cycle_active != prev_cycle or current_relay != prev_relay:
        oled_dirty = True

    if not cycle_active and scheduled_queue:
        duration = scheduled_queue.pop(0)
        if start_sequence(duration, "Scheduled"):
            oled_dirty = True

    # Refresh OLED once per second or immediately on state change
    if oled is not None and (oled_dirty or time.ticks_diff(now, last_oled_update) >= 1000):
        last_oled_update = now
        oled_dirty = False
        update_oled(now)

    time.sleep_ms(5)
