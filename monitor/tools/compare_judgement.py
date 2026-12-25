"""Models side by side on the judgement work, run once by hand:
python -m monitor.tools.compare_judgement --state-dir state --out report.md

On a copy of the live state (nothing is written back), writes every theatre's brief and both
regions' level assessments once per model: Claude Opus 5.5 (today's model), Claude Opus 5.6
and Claude Fable 5.2. The report shows them as A, B and C in a random order, so the writing
can be judged without knowing which model wrote it; which is which, and what each cost, is
printed only to the log. Matching is not compared: it has no answer to check against
without a person reading every case. Needs ANTHROPIC_API_KEY; costs a few dollars at most.
"""

import argparse
import copy
import random
from datetime import UTC, datetime
from pathlib import Path

import yaml

from pipeline.models import AnchorReading
from pipeline.store import state as old_state

from .. import fetching, settings, store
from ..ai.client import Ai
from ..briefing import brief
from ..scoring import score

MODELS = ("opus_55", "opus_56", "fable_52")


def run_model(name: str, d: Path, cfg: dict, cfg_score: dict, now: datetime) -> dict:
    """One model's briefs and assessments, from the same inputs as the live run."""
    ai_cfg = copy.deepcopy(cfg["ai"])
    for task in ("assess", "brief"):
        ai_cfg["tasks"][task]["models"] = [name]
    ai = Ai.from_env(ai_cfg)
    articles = store.load_articles(d)
    baselines = old_state.load_baselines(d)
    # No previous file: every theatre with reports is written, none is kept as unchanged.
    geo, stats = brief(articles, None, baselines, ai, True, now, cfg["brief"], cfg_score,
                       fetching.CONFIG)
    history = store.load_public(d, "history.json")
    summary = store.load_public(d, "summary.json") or {}
    anchors = [AnchorReading.model_validate(a) for a in summary.get("anchors", [])]
    terrorism = score("compare", store.load_incidents(d) or [], anchors, baselines,
                      copy.deepcopy(history["rows"]),
                      copy.deepcopy(store.load_json(d, "scoring.json", None)), ai, now,
                      cfg_score, cfg["score"]["max_events"])
    return {"geo": geo, "stats": stats, "terrorism": terrorism, "ai": ai.models[name]}


def theatre_text(t) -> list[str]:
    out = [f"- {line.text_sk or line.text_en}" for line in t.lines] or ["- (nič nenapísané)"]
    if t.sk_angle_sk or t.sk_angle_en:
        out.append(f"- *Slovenský uhol:* {t.sk_angle_sk or t.sk_angle_en}")
    for x in t.top_items:
        out.append(f"  - {x.summary_sk or x.summary_en}")
    return out


def region_text(r) -> list[str]:
    llm = r.llm
    if llm.status != "ok":
        return [f"- no assessment ({llm.status})"]
    out = [f"- level {llm.level} ({llm.position}), confidence {llm.confidence}"]
    out += [f"  - {d.text_sk or d.text_en}" for d in llm.drivers]
    if llm.what_changed_sk or llm.what_changed_en:
        out.append(f"  - *Čo sa zmenilo:* {llm.what_changed_sk or llm.what_changed_en}")
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m monitor.tools.compare_judgement")
    p.add_argument("--state-dir", type=Path, default=Path("state"))
    p.add_argument("--out", type=Path, default=Path("compare-judgement.md"))
    args = p.parse_args(argv)
    cfg = settings.load()
    cfg_score = yaml.safe_load((fetching.CONFIG / "scoring.yaml").read_text())
    now = datetime.now(UTC)
    results = {}
    for name in MODELS:
        results[name] = run_model(name, args.state_dir, cfg, cfg_score, now)
        m = results[name]["ai"]
        print(f"{name}: {m.calls} calls, {m.tokens_in} tokens in, {m.tokens_out} out, "
              f"about ${m.cost_usd:.3f}; brief {results[name]['stats']}", flush=True)

    order = list(MODELS)
    random.shuffle(order)
    letters = "ABC"[:len(order)]
    print("KEY (do not show before judging):", dict(zip(letters, order, strict=True)))
    shown = [results[n] for n in order]
    lines = [f"# Blind comparison of {len(order)} models ({now:%d %B %Y, %H:%M} UTC)", "",
             "The same reports and the same prompt went to every model. Which letter is which "
             "model is decided at random and kept out of this file.", ""]
    lines.append("## Brief, by theatre")
    for ts in zip(*(r["geo"].theatres for r in shown), strict=True):
        lines += ["", f"### {ts[0].name_sk}"]
        for letter, t in zip(letters, ts, strict=True):
            lines += ["", f"**{letter}**", "", *theatre_text(t)]
    lines += ["", "## Terrorism level assessment (the model's reading; the rules are weighed "
              "separately)"]
    if all(r["terrorism"] for r in shown):
        for region in ("SK", "EU"):
            rs = [getattr(r["terrorism"], region) for r in shown]
            lines += ["", f"### {region} (rules: level {rs[0].rules_level})"]
            for letter, r in zip(letters, rs, strict=True):
                lines += ["", f"**{letter}**", "", *region_text(r)]
    else:
        lines += ["", "No level could be computed from the stored data for every model."]
    args.out.write_text("\n".join(lines) + "\n")
    print(f"report written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
