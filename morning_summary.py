#!/usr/bin/env python3
"""
morning_summary.py - morning Discord report (cron 08:30): last 24 h of cycles (qa_log.jsonl) and how the
videos of the last 3 days perform (YouTube Analytics, read-only token; skipped silently without it).

  venv/bin/python3 morning_summary.py            # send
  venv/bin/python3 morning_summary.py --print    # only print (test)
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))


def build() -> str:
    from qa_gate import read_log
    lines = [f"☀️ **Ranni souhrn GTA6 Shorts** ({datetime.now().strftime('%d.%m. %H:%M')})"]

    recs = [r for r in read_log(24) if not r.get("dry_run")]
    ok = [r for r in recs if r.get("ok")]
    lines.append(f"\n**Posledni 24 h:** {len(ok)} nahrano, {len(recs) - len(ok)} vynechano/chyba")
    for r in recs:
        when = datetime.fromtimestamp(r["time"]).strftime("%H:%M")
        if r.get("ok"):
            lines.append(f"✅ {when} slot {r.get('slot') or '-'}: {r.get('title')} | {r.get('variant', '?')} "
                         f"{r.get('duration', '?')} s | skore {r.get('score', '?')} | {r.get('url', '')}")
        else:
            lines.append(f"❌ {when} slot {r.get('slot') or '-'}: {('; '.join(r.get('reasons') or []))[:220]}")
    if not recs:
        lines.append("⚠️ Zadny zaznam - bezi cron? (zkontroluj cron.log)")

    try:
        import gemini_client as gc
        st = gc.budget_state()
        runs = [r for r in gc._load().get("runs", []) if r.get("time", 0) >= time.time() - 86400]
        lines.append(f"\n**Gemini:** {st['spent_czk']:.1f} Kc utraceno v {st['month']} (povoleno k dnesku "
                     f"{st['allowance_czk']:.1f} Kc, {st['ratio'] * 100:.0f} %, limit {st['budget_czk']:.0f} Kc)")
        if runs:
            lines.append("Behy za 24 h: " + ", ".join(f"{r['paid_czk']:.2f} Kc (tokeny {r['equiv_czk']:.2f} Kc)"
                                                      for r in runs))
    except Exception as e:
        lines.append(f"\n(utrata nedostupna: {type(e).__name__})")

    try:
        import analytics_engine as ae
        hist = json.loads((BASE_DIR / "history.json").read_text(encoding="utf-8"))
        perf = ae.refresh_performance(hist)
        cutoff = time.time() - 3 * 86400
        recent = []
        for vid, r in perf.items():
            try:
                pub = datetime.fromisoformat(str(r["published"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                continue
            if pub >= cutoff:
                recent.append((pub, r))
        if recent:
            lines.append("\n**Videa za 3 dny (zatim):**")
            for pub, r in sorted(recent, key=lambda x: -x[0]):
                title = r["title"].replace("#Shorts", "").strip()
                avp = min(float(r.get("avg_view_pct") or 0), 100.0)
                lines.append(f"• {title[:60]} - {int(r.get('views') or 0)} views, {avp:.0f}% dodivano, "
                             f"+{int(r.get('subs') or 0)} sub | {r.get('length_variant') or '?'}")
            lines.append("_(Analytics maji zpozdeni 1-2 dny, cerstva videa ukazuji 0.)_")
    except Exception as e:
        lines.append(f"\n(statistiky nedostupne: {type(e).__name__})")
    return "\n".join(lines)


if __name__ == "__main__":
    text = build()
    if "--print" in sys.argv:
        print(text)
    else:
        import notifier
        notifier.send(text)
