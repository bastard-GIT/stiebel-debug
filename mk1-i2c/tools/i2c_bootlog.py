# Passiver I2C-Mitschnitt der LWZ 180 ueber den Mk1 (Hardware-I2C-Slave, nur lesen, sendet nichts auf den I2C-Bus).
# Vorlage: mk1-debug/tools/bootlog.py (CAN). Gedacht fuer die Suche nach Display-Haengern und fuer den LWZ-Boot.
#
# Zeichnet ohne Filter auf:
#   <prefix>_rx.jsonl      jeder Frame aus stiebel-i2c/rx (roh) plus Art: display (f7 20), werte (e3 20), taste (e3 30 20)
#   <prefix>_mqtt.jsonl    alle anderen Nachrichten unter stiebel-i2c/# und lwz180/# (status, availability, Werte)
#   <prefix>_events.jsonl  Start/Ende, Marker, ESP-Neustart, Tasten, Luecken im Display-Strom, Zaehler-Spruenge im Status
#
# Sieht nur General-Call-Frames (0x00) und Frames an die eigene Slave-Adresse, keinen gezielten Verkehr an 0x10/0x18.
#
# Sniffer-Kommando stiebel-i2c/cmd/sniff {"on":true,"mode":"all"} (nicht retained), alle 5 s erneut, damit ein
# ESP-Neustart nach spaetestens 5 s wieder aufgezeichnet wird. Am Ende Rueckkehr auf den Firmware-Standard
# {"on":true,"mode":"changed"}.
#
# Zugangsdaten: secrets.yaml mit mqtt_server/mqtt_port/mqtt_username/mqtt_password. Pfad aus STIEBEL_SECRETS,
# sonst mk1-i2c/secrets.yaml, sonst mk1-debug/secrets.yaml. Werte werden nie ausgegeben.
#
# Aufruf:
#   i2c_bootlog.py run <minuten> <out_prefix>     Mitschnitt; Ende nach <minuten>, bei Ctrl+C oder Datei <out_prefix>.stop
#   i2c_bootlog.py mark "<text>"                   Marker in laufenden Mitschnitt schreiben (z.B. "Display haengt")
import os, sys, time, json, threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "gui"))
from mqtt_secrets import load_mqtt_settings  # noqa: E402
import paho.mqtt.client as mqtt  # noqa: E402

T_SNIFF = "stiebel-i2c/cmd/sniff"
T_RX = "stiebel-i2c/rx"
T_STATUS = "stiebel-i2c/status"
T_MARK = "stiebel-i2c/mark"
SNIFF_ON = json.dumps({"on": True, "mode": "all"})
SNIFF_DEFAULT = json.dumps({"on": True, "mode": "changed"})
DISPLAY_GAP_S = 10.0  # Display-Frames (f7 20) kommen etwa alle 3 s (Mitschnitt 2026-12-11), einzeln bis 9 s
STATUS_COUNTERS = ("slave_recover", "slave_errors", "slave_overflow", "frames_dropped")


def _secrets_path():
    env = os.environ.get("STIEBEL_SECRETS")
    if env:
        return env
    for cand in (os.path.join(HERE, "..", "secrets.yaml"), os.path.join(HERE, "..", "..", "mk1-debug", "secrets.yaml")):
        if os.path.exists(cand):
            return cand
    return None


_settings = load_mqtt_settings(_secrets_path()) if _secrets_path() else None
if _settings is None:
    print("Keine MQTT-Zugangsdaten gefunden (STIEBEL_SECRETS, mk1-i2c/secrets.yaml, mk1-debug/secrets.yaml)")
    sys.exit(2)
host, port, user, pw = _settings


def kind_of(d):
    # d: Hex mit Adressbyte vorn (00 = General Call)
    p = d[2:]
    if p.startswith("f720"):
        return "display"
    if p.startswith("e33020"):
        return "taste"
    if p.startswith("e320"):
        return "werte"
    return "andere"


def mark(text):
    c = mqtt.Client(); c.username_pw_set(user, pw)
    c.connect(host, port, 30); c.loop_start()
    c.publish(T_MARK, json.dumps({"text": text, "ts": round(time.time(), 3)})).wait_for_publish(5)
    c.loop_stop(); c.disconnect()
    print("Marker gesendet:", text)


def run(minutes, prefix):
    os.makedirs(os.path.dirname(os.path.abspath(prefix)), exist_ok=True)
    f_rx = open(prefix + "_rx.jsonl", "a", encoding="utf-8")
    f_mq = open(prefix + "_mqtt.jsonl", "a", encoding="utf-8")
    f_ev = open(prefix + "_events.jsonl", "a", encoding="utf-8")
    stop_file = prefix + ".stop"
    lock = threading.Lock()
    st = {"rx": 0, "mq": 0, "last_t": None, "boots": 0, "last_disp": None, "gap": False,
          "kinds": {}, "cnt": {}, "lvl": None, "avail": {}}

    def event(kind, **kw):
        f_ev.write(json.dumps(dict({"ts": round(time.time(), 3), "ev": kind}, **kw), ensure_ascii=False) + "\n")
        f_ev.flush()
        print(time.strftime("%H:%M:%S"), kind, kw if kw else "", flush=True)

    def on_connect(c, u, fl, rc):
        c.subscribe("stiebel-i2c/#"); c.subscribe("lwz180/#")
        c.publish(T_SNIFF, SNIFF_ON)
        event("mqtt_connect", rc=rc)

    def on_disconnect(c, u, rc):
        event("mqtt_disconnect", rc=rc)

    def on_status(sj):
        for key in STATUS_COUNTERS:
            val = sj.get(key)
            old = st["cnt"].get(key)
            if old is not None and val is not None and val > old:
                event("zaehler", feld=key, wert=val, neu=val - old)
            if val is not None:
                st["cnt"][key] = val
        lvl = (sj.get("lvl_sda"), sj.get("lvl_scl"))
        if lvl != st["lvl"]:
            if st["lvl"] is not None or lvl != (1, 1):
                event("pegel", sda=lvl[0], scl=lvl[1])
            st["lvl"] = lvl

    def on_msg(c, u, m):
        now = round(time.time(), 3)
        with lock:
            if m.topic == T_RX:
                try:
                    frames = json.loads(m.payload)
                except ValueError:
                    event("rx_ungueltig", n=len(m.payload))
                    return
                for fr in frames:
                    t = fr.get("t")
                    if st["last_t"] is not None and t is not None and t + 1000 < st["last_t"]:
                        st["boots"] += 1
                        event("esp_neustart", t_alt=st["last_t"], t_neu=t)
                    if t is not None:
                        st["last_t"] = t
                    d = fr.get("d", "")
                    k = kind_of(d)
                    rec = {"ts": now, "t": t, "u": fr.get("u"), "d": d, "a": fr.get("a"), "f": fr.get("f"), "k": k}
                    f_rx.write(json.dumps(rec) + "\n")
                    st["rx"] += 1
                    st["kinds"][k] = st["kinds"].get(k, 0) + 1
                    if k == "display":
                        if st["gap"]:
                            event("display_wieder_da", luecke_s=round(now - st["last_disp"], 1))
                            st["gap"] = False
                        st["last_disp"] = now
                    elif k == "taste":
                        event("taste", d=d, a=fr.get("a"))
                    if "-" in (fr.get("a") or "") or fr.get("f"):
                        event("frame_auffaellig", d=d, a=fr.get("a"), f=fr.get("f"))
                return
            if m.topic == T_MARK:
                try:
                    event("marker", **json.loads(m.payload))
                except (ValueError, TypeError):
                    event("marker", text=m.payload.decode("utf-8", "replace"))
                return
            if m.topic == T_SNIFF:
                return
            v = m.payload.decode("utf-8", "replace")
            f_mq.write(json.dumps({"ts": now, "topic": m.topic, "retained": bool(m.retain), "v": v},
                                  ensure_ascii=False) + "\n")
            st["mq"] += 1
            if m.topic == T_STATUS:
                try:
                    on_status(json.loads(v))
                except ValueError:
                    pass
            elif m.topic.endswith("availability"):
                if st["avail"].get(m.topic) != v:
                    st["avail"][m.topic] = v
                    event("verfuegbarkeit", topic=m.topic, v=v)

    c = mqtt.Client(); c.username_pw_set(user, pw)
    c.on_connect = on_connect; c.on_disconnect = on_disconnect; c.on_message = on_msg
    c.connect(host, port, 30); c.loop_start()
    event("start", minuten=minutes, prefix=os.path.basename(prefix))
    end = time.time() + minutes * 60
    n = 0
    try:
        while time.time() < end and not os.path.exists(stop_file):
            time.sleep(1); n += 1
            with lock:
                if st["last_disp"] is not None and not st["gap"] and time.time() - st["last_disp"] > DISPLAY_GAP_S:
                    st["gap"] = True
                    event("display_luecke", seit_s=round(time.time() - st["last_disp"], 1))
            if n % 5 == 0:
                c.publish(T_SNIFF, SNIFF_ON)
                with lock:
                    f_rx.flush(); f_mq.flush()
            if n % 60 == 0:
                with lock:
                    print(time.strftime("%H:%M:%S"), "rx", st["rx"], st["kinds"], "mqtt", st["mq"],
                          "esp-neustarts", st["boots"], flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        c.publish(T_SNIFF, SNIFF_DEFAULT).wait_for_publish(5)
        time.sleep(1)
        with lock:
            event("ende", rx=st["rx"], arten=st["kinds"], mqtt=st["mq"], esp_neustarts=st["boots"])
        c.loop_stop(); c.disconnect()
        f_rx.close(); f_mq.close(); f_ev.close()
        if os.path.exists(stop_file):
            os.remove(stop_file)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "run":
        run(float(sys.argv[2]), sys.argv[3])
    elif len(sys.argv) >= 3 and sys.argv[1] == "mark":
        mark(" ".join(sys.argv[2:]))
    else:
        print("i2c_bootlog.py run <minuten> <out_prefix> | i2c_bootlog.py mark <text>"); sys.exit(1)
