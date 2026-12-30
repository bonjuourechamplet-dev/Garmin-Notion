"""Recupere les donnees de recuperation Garmin et les ecrit dans une base Notion.
Variables d'environnement : GARMIN_TOKENS (de get_tokens.py), NOTION_TOKEN,
NOTION_DATABASE_ID, et en option GARMIN_EMAIL / GARMIN_PASSWORD et DAYS."""
import base64, datetime as dt, os, pathlib, sys, traceback
import requests
from garminconnect import Garmin

NOTION = "https://api.notion.com/v1"
NOTION_TOKEN = os.environ["NOTION_TOKEN"].strip().strip('"').strip("'")
HEAD = {
    "Authorization": "Bearer " + NOTION_TOKEN,
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}
DB = os.environ["NOTION_DATABASE_ID"].replace("-", "").strip()

# Colonnes de la base (creees automatiquement si absentes)
NUM = ["VFC nuit (ms)", "VFC 7 j (ms)", "FC repos", "Score sommeil",
       "Sommeil (h)", "Profond (min)", "Paradoxal (min)", "Eveils (min)",
       "Body Battery reveil", "Disposition", "Respiration nuit", "Stress moyen",
       "SpO2 nuit (%)", "SpO2 min (%)", "VO2max", "VO2max course", "Charge aigue", "Charge chronique",
       "Ratio charge", "Siestes (min)", "Siestes estimees (min)", "Sommeil total 24 h (h)",
       "Calories totales", "Calories actives", "Calories repos",
       "Poids (kg)", "Temp. cutanee (C)", "Temp. cutanee ecart (C)"]
TXT = ["Statut VFC", "Niveau disposition", "Statut entrainement"]


def login():
    """Utilise d'abord le jeton garde en cache par GitHub (mis a jour a chaque passage),
    sinon le secret GARMIN_TOKENS, sinon email/mot de passe."""
    tokdir = pathlib.Path(os.environ.get("GARMIN_TOKEN_DIR", str(pathlib.Path.home() / ".garminconnect")))
    tokdir.mkdir(parents=True, exist_ok=True)
    cached = list(tokdir.glob("*.json"))
    email = os.environ.get("GARMIN_EMAIL") or None
    pwd = os.environ.get("GARMIN_PASSWORD") or None

    def from_secret():
        blob = "".join(os.environ.get("GARMIN_TOKENS", "").split())
        if "|" not in blob:
            print("[diag] secret GARMIN_TOKENS vide ou mal copie")
            return False
        name, b64 = blob.split("|", 1)
        (tokdir / name).write_bytes(base64.b64decode(b64 + "=" * (-len(b64) % 4)))
        print(f"[diag] jeton charge depuis le secret GARMIN_TOKENS ({name})")
        return True

    attempts = []
    if cached:
        print(f"[diag] jeton trouve dans le cache : {[c.name for c in cached]}")
        attempts.append("cache")
    attempts.append("secret")
    last = None
    for src in attempts:
        if src == "secret":
            for c in tokdir.glob("*.json"):
                c.unlink()
            if not from_secret():
                continue
        g = Garmin(email, pwd)
        try:
            g.login(str(tokdir))
            print(f"[diag] connexion Garmin OK (source : {src})")
            save_tokens(g, tokdir)
            return g
        except Exception as e:
            last = e
            print(f"[diag] connexion refusee avec le jeton ({src}) : {type(e).__name__}: {e}")
    if email and pwd:
        for c in tokdir.glob("*.json"):
            c.unlink()
        g = Garmin(email, pwd)
        g.login(str(tokdir))
        print("[diag] connexion Garmin OK (source : email/mot de passe)")
        save_tokens(g, tokdir)
        return g
    print("[diag] aucun jeton valide : relance get_tokens.py et mets a jour le secret GARMIN_TOKENS")
    raise last


def save_tokens(g, tokdir):
    """Force l'ecriture des jetons (eventuellement rafraichis) pour le prochain passage."""
    for obj in (g, getattr(g, "client", None), getattr(g, "garth", None)):
        if obj is None:
            continue
        for meth in ("save_tokens", "dump", "save"):
            f = getattr(obj, meth, None)
            if callable(f):
                try:
                    f(str(tokdir))
                    print(f"[diag] jetons sauvegardes via {type(obj).__name__}.{meth}")
                    return
                except Exception:
                    pass
    print(f"[diag] jetons dans le dossier : {[c.name for c in tokdir.glob('*.json')]}")


def safe(f, *a):
    try:
        return f(*a)
    except Exception as e:
        print(f"  ! {getattr(f, '__name__', f)}: {e}")
        return None


def dig(d, *keys):
    for k in keys:
        if isinstance(d, list):
            d = d[0] if d else None
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def find(obj, key, depth=0):
    """Cherche une cle n'importe ou dans une reponse Garmin imbriquee."""
    if depth > 8 or obj is None:
        return None
    if isinstance(obj, dict):
        if obj.get(key) not in (None, ""):
            return obj[key]
        for v in obj.values():
            r = find(v, key, depth + 1)
            if r not in (None, ""):
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find(v, key, depth + 1)
            if r not in (None, ""):
                return r
    return None


def call(g, name, *a):
    f = getattr(g, name, None)
    return safe(f, *a) if f else None


STRESS_FLOOR, STRESS_CEIL = 15, 25   # seuil "sommeil" borne entre ces valeurs
MIN_BLOCK = 20       # duree minimale d'une sieste estimee (min)
MAX_GAP = 7          # trou maximal entre deux mesures (min)
MAX_SPIKES = 2       # mesures consecutives au-dessus du seuil tolerees (~6 min)
SPIKE_CAP = 40       # au-dela, c'est un vrai reveil : la sieste s'arrete


def _ms(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "")).replace(
            tzinfo=dt.timezone.utc).timestamp() * 1000
    except Exception:
        return None


def estimate_naps(g, s, sl, rhr):
    stress = call(g, "get_stress_data", s) or {}
    pts = [(p[0], p[1]) for p in (stress.get("stressValuesArray") or [])
           if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] and p[1] is not None]
    if not pts:
        return None
    bb = []
    for p in stress.get("bodyBatteryValuesArray") or []:
        nums = [x for x in p[1:] if isinstance(x, (int, float))] if isinstance(p, (list, tuple)) else []
        if p and nums:
            bb.append((p[0], nums[0]))
    hr = call(g, "get_heart_rates", s) or {}
    hrs = [(p[0], p[1]) for p in (hr.get("heartRateValues") or [])
           if isinstance(p, (list, tuple)) and len(p) >= 2 and p[1]]
    n_start, n_end = _ms(sl.get("sleepStartTimestampGMT")), _ms(sl.get("sleepEndTimestampGMT"))

    # Seuil personnalise : niveau de stress de TA nuit (85e centile), borne 15-25
    night = sorted(v for t, v in pts if n_start and n_end and n_start <= t <= n_end and v >= 0)
    thr = night[int(len(night) * 0.85)] if len(night) >= 20 else 20
    thr = max(STRESS_FLOOR, min(STRESS_CEIL, thr))
    print(f"  seuil de stress sommeil : {thr}")

    def daytime(ts):
        if n_start and n_end and n_start - 30 * 60000 <= ts <= n_end + 10 * 60000:
            return False                      # nuit principale (et ses bords)
        h = dt.datetime.fromtimestamp(ts / 1000).hour
        return 5 <= h < 21                    # pas la nuit suivante

    blocks, start, last_calm, last_ts, spikes = [], None, None, None, 0
    for ts, v in sorted(pts):
        ok_time = daytime(ts) and v >= 0
        gap_ok = last_ts is not None and (ts - last_ts) / 60000 <= MAX_GAP
        calm = ok_time and v <= thr
        if start is not None and ok_time and gap_ok and (calm or (v <= SPIKE_CAP and spikes < MAX_SPIKES)):
            if calm:
                last_calm, spikes = ts, 0
            else:
                spikes += 1
        else:
            if start is not None and last_calm > start:
                blocks.append((start, last_calm))
            start, last_calm, spikes = (ts, ts, 0) if calm else (None, None, 0)
        last_ts = ts
    if start is not None and last_calm > start:
        blocks.append((start, last_calm))

    total = 0
    for a, b in blocks:
        mins = (b - a) / 60000
        if mins < MIN_BLOCK:
            continue
        inside = sorted(h for t, h in hrs if a <= t <= b)
        if rhr and inside and inside[len(inside) // 2] > rhr + 12:
            continue                          # FC trop haute : repos eveille
        b0 = [l for t, l in bb if t <= a + 5 * 60000]
        b1 = [l for t, l in bb if t <= b]
        if b0 and b1 and b1[-1] - b0[-1] < 2:
            continue                          # Body Battery qui ne remonte pas
        hh = lambda t: dt.datetime.fromtimestamp(t / 1000).strftime("%H:%M")
        print(f"  sieste estimee {hh(a)}-{hh(b)} ({round(mins)} min)")
        total += mins
    return round(total)


def find_like(obj, words, depth=0, path=""):
    """Premiere valeur numerique dont le nom de cle contient tous les mots (sans casse)."""
    if depth > 8 or obj is None:
        return None
    items = obj.items() if isinstance(obj, dict) else enumerate(obj) if isinstance(obj, list) else []
    for k, v in items:
        if isinstance(k, str) and all(w in k.lower() for w in words) and isinstance(v, (int, float)) \
                and not isinstance(v, bool):
            return k, v
        r = find_like(v, words, depth + 1)
        if r:
            return r
    return None


def keys_like(obj, word, depth=0, out=None):
    out = set() if out is None else out
    if depth > 8 or obj is None:
        return out
    items = obj.items() if isinstance(obj, dict) else enumerate(obj) if isinstance(obj, list) else []
    for k, v in items:
        if isinstance(k, str) and word in k.lower():
            out.add(k)
        keys_like(v, word, depth + 1, out)
    return out


def skin_temps(g, start, end):
    """Temperature cutanee nocturne (moyenne de la nuit, en C) par date, via sleep-service/stats.
    Interroge par tranches de 28 jours."""
    out = {}
    d0 = start
    while d0 <= end:
        d1 = min(end, d0 + dt.timedelta(days=27))
        url = f"/sleep-service/stats/sleep/daily/{d0.isoformat()}/{d1.isoformat()}"
        try:
            data = g.connectapi(url)
        except Exception as e:
            print(f"  [diag] temperature cutanee : {url} -> {type(e).__name__}")
            data = None

        def walk(o, depth=0):
            if depth > 6 or o is None:
                return
            if isinstance(o, dict):
                day = o.get("calendarDate")
                if day:
                    r = find_like(o, ["skintempc"]) or find_like(o, ["averageskintempc"])
                    if r and r[1] not in (None, 0):
                        out[str(day)[:10]] = round(float(r[1]), 2)
                for v in o.values():
                    walk(v, depth + 1)
            elif isinstance(o, list):
                for v in o:
                    walk(v, depth + 1)
        walk(data)
        d0 = d1 + dt.timedelta(days=1)
    print(f"  [diag] temperature cutanee : {len(out)} nuit(s) trouvee(s)")
    return out


def collect(g, day, i_day=1):
    s = day.isoformat()
    hrv = safe(g.get_hrv_data, s) or {}
    sleep = safe(g.get_sleep_data, s) or {}
    stats = safe(g.get_stats, s) or {}
    ready = safe(g.get_training_readiness, s)
    sl = sleep.get("dailySleepDTO") or {}
    secs = lambda k: (sl.get(k) or 0) / 60
    row = {
        "VFC nuit (ms)": dig(hrv, "hrvSummary", "lastNightAvg"),
        "VFC 7 j (ms)": dig(hrv, "hrvSummary", "weeklyAvg"),
        "Statut VFC": dig(hrv, "hrvSummary", "status"),
        "FC repos": stats.get("restingHeartRate") or sleep.get("restingHeartRate"),
        "Score sommeil": dig(sl, "sleepScores", "overall", "value"),
        "Sommeil (h)": round(secs("sleepTimeSeconds") / 60, 2) if sl.get("sleepTimeSeconds") else None,
        "Profond (min)": round(secs("deepSleepSeconds")) if sl.get("deepSleepSeconds") else None,
        "Paradoxal (min)": round(secs("remSleepSeconds")) if sl.get("remSleepSeconds") else None,
        "Eveils (min)": round(secs("awakeSleepSeconds")) if sl.get("awakeSleepSeconds") is not None else None,
        "Body Battery reveil": stats.get("bodyBatteryAtWakeTime") or stats.get("bodyBatteryHighestValue"),
        "Disposition": dig(ready, "score"),
        "Niveau disposition": dig(ready, "level"),
        "Respiration nuit": sl.get("averageRespirationValue"),
        "Stress moyen": stats.get("averageStressLevel"),
        # Depense energetique de la journee (la ligne de la veille est completee le lendemain)
        "Calories totales": stats.get("totalKilocalories"),
        "Calories actives": stats.get("activeKilocalories"),
        "Calories repos": stats.get("bmrKilocalories"),
    }
    # Siestes : Garmin les compte a part (hors score de sommeil et hors VFC de la nuit)
    nap = find(sleep, "napTimeSeconds")
    if nap is None:
        naps = find(sleep, "dailyNapDTOS") or find(sleep, "napList") or []
        tot = 0
        for n in naps if isinstance(naps, list) else []:
            if isinstance(n, dict):
                d = n.get("napTimeSec") or n.get("napTimeSeconds") or n.get("durationInSeconds")
                if d is None and n.get("napStartTimestampGMT") and n.get("napEndTimestampGMT"):
                    try:
                        d = (dt.datetime.fromisoformat(str(n["napEndTimestampGMT"]).replace("Z", "")) -
                             dt.datetime.fromisoformat(str(n["napStartTimestampGMT"]).replace("Z", ""))).total_seconds()
                    except Exception:
                        d = None
                tot += d or 0
        nap = tot or None
    row["Siestes (min)"] = round(nap / 60) if nap else 0
    # Siestes estimees : periodes calmes hors nuit (stress tres bas + FC proche du repos + Body Battery qui remonte)
    est = estimate_naps(g, s, sl, row.get("FC repos"))
    row["Siestes estimees (min)"] = est
    main_h = (sl.get("sleepTimeSeconds") or 0) / 3600
    extra_s = max(nap or 0, (est or 0) * 60)
    row["Sommeil total 24 h (h)"] = round(main_h + extra_s / 3600, 2) if (main_h or extra_s) else None
    # Poids : seulement les jours ou tu t'es pese (Garmin Connect / balance)
    bc = call(g, "get_body_composition", s)
    w = None
    for e in (bc or {}).get("dateWeightList") or []:
        if isinstance(e, dict) and e.get("weight"):
            w = e["weight"]
    if w:
        row["Poids (kg)"] = round(w / 1000 if w > 1000 else w, 1)
    spo2 = call(g, "get_spo2_data", s)
    row["SpO2 nuit (%)"] = find(spo2, "avgSleepSpO2") or find(spo2, "averageSpO2")
    row["SpO2 min (%)"] = find(spo2, "lowestSpO2")
    maxm = call(g, "get_max_metrics", s)
    cyc = find(maxm, "cycling")
    gen = find(maxm, "generic")
    row["VO2max"] = find(cyc, "vo2MaxPreciseValue") or find(cyc, "vo2MaxValue")
    row["VO2max course"] = find(gen, "vo2MaxPreciseValue") or find(gen, "vo2MaxValue")
    ts = call(g, "get_training_status", s)
    st = find(ts, "trainingStatusFeedbackPhrase") or find(ts, "trainingStatus")
    labels = {"PRODUCTIVE": "Productif", "MAINTAINING": "Maintien", "PEAKING": "Pic de forme",
              "RECOVERY": "Recuperation", "UNPRODUCTIVE": "Improductif", "OVERREACHING": "Surcharge",
              "DETRAINING": "Desentrainement", "STRAINED": "Sous tension"}
    if isinstance(st, str):
        base = st.split("_")[0].upper()
        st = labels.get(base, st)
    row["Statut entrainement"] = st
    row["Charge aigue"] = find(ts, "dailyTrainingLoadAcute")
    row["Charge chronique"] = find(ts, "dailyTrainingLoadChronic")
    row["Ratio charge"] = find(ts, "dailyAcuteChronicWorkloadRatio")
    if not row["VO2max"]:
        cyc2 = find(ts, "cycling")
        row["VO2max"] = find(cyc2, "vo2MaxPreciseValue") or find(cyc2, "vo2MaxValue")
    for k in ("SpO2 nuit (%)", "SpO2 min (%)", "VO2max", "VO2max course", "Charge aigue", "Charge chronique", "Ratio charge"):
        try:
            if row.get(k) is not None:
                row[k] = round(float(row[k]), 2)
        except (TypeError, ValueError):
            row[k] = None
    return {k: v for k, v in row.items() if v not in (None, "", -1, -2)}


def ensure_columns():
    props = {n: {"number": {}} for n in NUM}
    props.update({n: {"rich_text": {}} for n in TXT})
    props["Date"] = {"date": {}}
    r = requests.patch(f"{NOTION}/databases/{DB}", headers=HEAD, json={"properties": props})
    r.raise_for_status()
    title = next(k for k, v in r.json()["properties"].items() if v["type"] == "title")
    return title


def upsert(title, day, row):
    props = {title: {"title": [{"text": {"content": day.isoformat()}}]},
             "Date": {"date": {"start": day.isoformat()}}}
    for k, v in row.items():
        props[k] = {"number": float(v)} if k in NUM else {"rich_text": [{"text": {"content": str(v)}}]}
    q = requests.post(f"{NOTION}/databases/{DB}/query", headers=HEAD,
                      json={"filter": {"property": "Date", "date": {"equals": day.isoformat()}}})
    q.raise_for_status()
    hits = q.json()["results"]
    if hits:
        r = requests.patch(f"{NOTION}/pages/{hits[0]['id']}", headers=HEAD, json={"properties": props})
    else:
        r = requests.post(f"{NOTION}/pages", headers=HEAD,
                          json={"parent": {"database_id": DB}, "properties": props})
    r.raise_for_status()


def main():
    g = login()
    title = ensure_columns()
    days = int(os.environ.get("DAYS", "2"))
    today = dt.date.today()
    ok = 0
    # Temperature cutanee : on prend 28 jours de plus pour calculer ta normale
    temps = skin_temps(g, today - dt.timedelta(days=days + 28), today)
    for i in range(days):
        day = today - dt.timedelta(days=i)
        row = collect(g, day, i)
        t = temps.get(day.isoformat())
        if t is not None:
            row["Temp. cutanee (C)"] = t
            base = [v for k, v in temps.items()
                    if (day - dt.timedelta(days=28)).isoformat() <= k < day.isoformat()]
            if len(base) >= 5:
                row["Temp. cutanee ecart (C)"] = round(t - sum(base) / len(base), 2)
        print(day, row)
        if row:
            upsert(title, day, row)
            ok += 1
    print(f"Termine : {ok} jour(s) ecrit(s) dans Notion.")
    if ok == 0:
        sys.exit("Aucune donnee recuperee.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
