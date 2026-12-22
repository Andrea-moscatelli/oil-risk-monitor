import json, re, os
from io import StringIO
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pandas as pd
import requests
import tracker

DATA=Path("data")
DATA.mkdir(exist_ok=True)
H={"User-Agent":"Mozilla/5.0 OilRiskMonitor/1.0"}

def get(url):
    r=requests.get(url,headers=H,timeout=30)
    r.raise_for_status()
    return r.text

def parse_vlcc():
    url="https://commodityscope.com/freight/indices/commodityscope-vlcc-freight-index"
    tables=pd.read_html(StringIO(get(url)))
    # la pagina ha più tabelle: serve quella con una colonna data e una "Value (points)" (in passato "... Index")
    for t in tables:
        t.columns=[str(c).strip() for c in t.columns]
        dc=next((c for c in t.columns if c.lower()=="date"),None)
        ic=next((c for c in t.columns if re.search(r"value|index",c,re.I)),None)
        if dc and ic: break
    else:
        raise RuntimeError("VLCC: tabella dello storico non trovata, la pagina è cambiata")
    t[dc]=pd.to_datetime(t[dc],errors="coerce")
    t[ic]=pd.to_numeric(t[ic].astype(str).str.replace(",",""),errors="coerce")
    t=t.dropna(subset=[dc,ic]).sort_values(dc)
    h=[{"date":x[dc].strftime("%Y-%m-%d"),"value":float(x[ic])} for _,x in t.tail(30).iterrows()]
    if len(h)<2: raise RuntimeError("VLCC: meno di due valori leggibili nello storico")
    latest=h[-1]; prev=h[-2]
    old=h[-3] if len(h)>=3 else prev
    return {"latest":latest["value"],"date":latest["date"],
            "change1d":(latest["value"]/prev["value"]-1)*100,
            "change48h":(latest["value"]/old["value"]-1)*100,
            "history":h}

UKMTO_ROWS_JS="""() => [...document.querySelectorAll('table tbody tr')].map(tr =>
    Object.fromEntries([...tr.querySelectorAll('td[data-label]')].map(td => [td.dataset.label, td.innerText.trim()])))"""

def fetch_ukmto_rows(url,cutoff,max_pages=50):
    """La tabella degli incidenti di UKMTO è caricata via JavaScript e paginata (dal più recente):
    serve un browser vero. Scorre le pagine finché non trova righe più vecchie di cutoff."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b=p.chromium.launch()
        try:
            pg=b.new_page(user_agent=H["User-Agent"])
            pg.goto(url,wait_until="domcontentloaded",timeout=60000)
            try:
                pg.wait_for_selector("table tbody tr td[data-label='Issue date']",timeout=30000)
            except Exception:
                text=pg.inner_text("body")
                (DATA/"ukmto_debug.txt").write_text(text[:3000],encoding="utf-8")
                if re.search(r"just a moment|checking your browser|verify you are human|access denied",text[:1500],re.I):
                    raise RuntimeError("UKMTO ha bloccato il browser automatico (pagina di verifica anti-bot)")
                raise RuntimeError("UKMTO: tabella degli incidenti non trovata, la pagina è cambiata")
            # il banner dei cookie copre la tabella e blocca i click: se c'è, li rifiuto
            try:
                pg.get_by_role("button",name=re.compile("do not accept",re.I)).click(timeout=5000)
            except Exception:
                pass
            rows=[]
            for _ in range(max_pages):
                page=pg.evaluate(UKMTO_ROWS_JS)
                rows+=page
                if any(ukmto_date(r)<cutoff for r in page): return rows
                nxt=pg.locator("button[aria-label='Next page']")
                if nxt.count()!=1: raise RuntimeError("UKMTO: pulsante di paginazione non trovato, la pagina è cambiata")
                if nxt.is_disabled(): return rows
                old=pg.locator("table tbody").inner_text()
                nxt.click(timeout=15000)
                pg.wait_for_function("old => { const b=document.querySelector('table tbody'); return b && b.innerText.trim() && b.innerText.trim()!==old.trim(); }",
                                     arg=old,timeout=15000)
            raise RuntimeError("UKMTO: troppe pagine di incidenti")
        finally:
            b.close()

def ukmto_date(row):
    return datetime.strptime(row["Issue date"],"%d/%m/%Y").date()

def ukmto_events(rows,today,days=7):
    # nessuna riga o colonne diverse = pagina cambiata: meglio un errore che un falso "0 attacchi"
    needed={"Reference","Issue date","Category type","Region","Vessel type"}
    if not rows or any(needed-r.keys() for r in rows):
        raise RuntimeError("UKMTO: formato della tabella non riconosciuto")
    cutoff=today-timedelta(days=days)
    latest={}
    for r in rows:
        latest.setdefault(r["Reference"],r)   # gli aggiornamenti ripetono il numero: vale il più recente (il primo)
    out=[]
    for r in latest.values():
        dt=ukmto_date(r); kind=r["Category type"].title()
        if cutoff<=dt<=today and kind in ("Attack","Suspicious Activity"):
            out.append({"date":dt.isoformat(),"type":kind,
                        "title":f"UKMTO #{r['Reference']} · {r['Vessel type']} · {r['Region']}"})
    return sorted(out,key=lambda x:x["date"],reverse=True),cutoff

def parse_ukmto(url="https://www.ukmto.org/recent-incidents"):
    now=datetime.now(timezone.utc).date()
    out,cutoff=ukmto_events(fetch_ukmto_rows(url,now-timedelta(days=7)),now)
    print("UKMTO: eventi trovati nella finestra:",len(out))
    attacks=[e for e in out if e["type"]=="Attack"]
    return {"count":len(attacks),"window":f"{cutoff.isoformat()} → {now.isoformat()}",
            "change7dText":f"{len(attacks)} attacchi verificati UKMTO",
            "events":out[:30]}

def parse_eia():
    # API ufficiale, serie WTTSTUS1 (greggio + prodotti, SPR inclusa). Valori in MIGLIAIA di barili (Mbbl).
    # La chiave va nell'header e non nell'URL, così non può finire nei messaggi di errore.
    # Niente H: EIA risponde 403 allo User-Agent che imita un browser.
    # Senza EIA_API_KEY usa la chiave dimostrativa pubblica, che ha limiti di richieste molto bassi.
    r=requests.get("https://api.eia.gov/v2/petroleum/stoc/wstk/data/",timeout=30,
        headers={"X-Api-Key":os.environ.get("EIA_API_KEY") or "DEMO_KEY"},
        params={"frequency":"weekly","data[0]":"value","facets[series][]":"WTTSTUS1",
                "sort[0][column]":"period","sort[0][direction]":"desc","length":6})
    r.raise_for_status()
    rows=r.json()["response"]["data"]
    hist=[{"date":x["period"],"value":float(x["value"])} for x in reversed(rows)]
    if len(hist)<2: raise RuntimeError("EIA: dati insufficienti")
    latest=int(hist[-1]["value"]); change=latest-int(hist[-2]["value"])
    print("EIA:",hist[-2:],"change (Mbbl):",change)
    return {"latest":latest,"change":change,"date":hist[-1]["date"],"history":hist}

def score(v,a,s):
    # Indicative stress score:
    # freight momentum 0-4, attacks 0-3, stocks draw 0-3.
    sf=4 if v["change48h"]>=20 else 3 if v["change48h"]>=10 else 2 if v["change48h"]>=5 else 1 if v["change48h"]>0 else 0
    sa=3 if a["count"]>=8 else 2 if a["count"]>=4 else 1 if a["count"]>=1 else 0
    ss=3 if s["change"]<=-5000 else 2 if s["change"]<0 else 0   # Mbbl: -5000 = -5 mln bbl
    n=sf+sa+ss
    label=("Tensione molto elevata" if n>=8 else "Tensione elevata" if n>=6 else "Segnale misto/attenzione" if n>=3 else "Pressione bassa")
    return {"value":n,"label":label,"signal":tracker.signal_for(n)}

def load_json(path,default):
    return json.loads(path.read_text()) if path.exists() else default

def collect(now):
    """Legge le tre fonti. Se una fallisce riusa il suo ultimo valore valido, marcato "stale"."""
    old=load_json(DATA/"latest.json",{})
    out={}; failed=[]
    for key,name,parse in (("vlcc","VLCC",parse_vlcc),("attacks","UKMTO",parse_ukmto),("stocks","EIA",parse_eia)):
        try:
            out[key]={**parse(),"stale":False,"fetched_at":now.isoformat()}
        except Exception as e:
            msg=" ".join(f"{type(e).__name__}: {e}".split())[:300]
            print(f"::warning title=Fonte {name} non disponibile::{msg}")   # visibile nel riepilogo di Actions
            failed.append(name)
            if key not in old: raise
            out[key]={**old[key],"stale":True,"fetched_at":old[key].get("fetched_at",old["updated_at"])}
    if len(failed)==3: raise RuntimeError("Nessuna fonte disponibile")
    return out["vlcc"],out["attacks"],out["stocks"],failed

def main(now=None):
    now=now or datetime.now(timezone.utc)
    v,a,s,failed=collect(now)
    sc=score(v,a,s)

    # --- prezzo Brent (se fallisce, il resto della dashboard continua a funzionare) ---
    try:
        brent=tracker.fetch_brent()
    except Exception as e:
        print("Brent non disponibile:",e)
        brent=None

    payload={"updated_at":now.isoformat(),"vlcc":v,"attacks":a,"stocks":s,"score":sc,
             "brent":{"price":brent["price"],"ts":brent["ts"]} if brent else None}
    (DATA/"latest.json").write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding="utf-8")

    # append a snapshot
    p=DATA/"history.json"
    hist=load_json(p,[])
    hist.append({"timestamp":payload["updated_at"],"vlcc":v["latest"],"attacks":a["count"],"stocks":s["latest"],
                 "score":sc["value"],"brent":brent["price"] if brent else None})
    p.write_text(json.dumps(hist[-1000:],ensure_ascii=False,indent=2),encoding="utf-8")

    # --- track record: verifica i segnali pendenti, registra quello nuovo (solo a mercato aperto), ricalcola le statistiche ---
    tp=DATA/"track_record.json"
    records=load_json(tp,[])
    if brent:
        # anche a mercato chiuso: così i segnali del venerdì si chiudono lunedì
        tracker.evaluate_pending(records,brent["bars"],now)

    last=datetime.fromisoformat(records[-1]["timestamp"]) if records else None
    if failed:
        print("Segnale non registrato nel track record, fonti non aggiornate:",", ".join(failed))
    elif not last or now-last>=timedelta(minutes=45):   # evita doppioni se Actions parte due volte
        rec=tracker.new_record(sc["value"],brent,now) # None se il mercato è chiuso
        if rec:
            records.append(rec)

    tp.write_text(json.dumps(records,ensure_ascii=False,indent=1),encoding="utf-8")
    (DATA/"accuracy.json").write_text(json.dumps(tracker.summarize(records,now),ensure_ascii=False,indent=2),encoding="utf-8")

if __name__=="__main__":
    main()
