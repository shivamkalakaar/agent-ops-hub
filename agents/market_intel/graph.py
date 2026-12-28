"""LinkedIn agent: two LangGraph workflows.

collect (daily):  fetch → dedupe → score → store
draft (Sun/Tue/Thu): a coordinator and six specialists (core/orchestrator.py, agents/market_intel/supervisor.py):
                  load_items → coordinator ⇄ {scout, researcher, writer, editor, fact_checker, final_check}
                  → finish (pending approval). Every decision and turn is a row in agent_steps: the live timeline.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from typing import TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from core import drafting, humanizer, lessons, llm, novelty, orchestrator, settings as settings_mod
from core.steps import step
from core.config import CONFIG, load_json
from core.drafting import (BANNED, HUMANIZER_WEIGHT, MIN_SCORE, SHORT_POST_WORDS, overall_score,  # noqa: F401 (re-exported)
                           style_examples)
from core.feeds import fetch_all, fetch_article
from agents.market_intel import specialists, supervisor
from agents.market_intel.roster import AGENT, AUTHOR, PROMPTS, SPECIALISTS

prompt = drafting.prompt_loader(PROMPTS)
_sources_block = drafting.sources_block
SCORE_BATCH = 20
MAX_CHARS = 1500  # his structured posts run ~1,250; LinkedIn allows 3,000
MAX_HASHTAGS = 3
MAX_LIST_ITEMS = 8
# Readability (2026-11-04: technical followers found the posts too dense). What made the hard ones hard was unexplained
# specs and codes (FP8, TP8, NVFP4, KDA, MLA, KV) and run-on sentences, not the count of plain numbers: the debt post
# that did well has 13 dollar amounts and rates. The best posts have at most 1 code and no sentence over 40 words.
MAX_CODES = 3
MAX_NUMBERS = 15  # a ceiling, not the target (the prompt asks for about six): Shivam's own posts run up to 15, the drafts that lost readers 19-20
MAX_SENTENCE_WORDS = 40
KNOWN_CODES = {"AI", "AGI", "API", "APIS", "GPU", "GPUS", "CPU", "LLM", "LLMS", "CEO", "CTO", "CFO", "US", "USA", "UK", "EU",
               "IPO", "AMD", "IBM", "MIT", "UIUC", "GPT", "CNN", "ARR", "SAAS", "IT", "OK", "AWS", "TV", "PC", "NVIDIA", "GB", "TB", "MB",
               "GW", "MW", "KW", "USD", "Q1", "Q2", "Q3", "Q4", "H1", "H2"}
WORDS = (60, 240)  # guardrail band; each structure sets its own target (prompts/formats.md, mostly 140-180)
# Moves the agent kept reusing until every post had the same shape. Any of them sends a draft back for a rewrite.
TEMPLATE_MOVES = [
    (r"\bnext time (?:a|your) vendor\b", "the \"next time a vendor pitches you\" closer"),
    (r"\bbefore your next (?:renewal|contract|demo|pitch|meeting|vendor)\b", "the \"before your next renewal\" closer"),
    (r"\bI'd stop \w+.{0,80}?\band start\b", "the \"I'd stop X and start Y\" line"),
    (r"\bjust became an?\b", "the \"X just became Y\" hook"),
    (r"\bread it that way\b", "\"read it that way\""),
    (r"(?:^|\n|[.!?][\"”')]? )(?:my read|my bet|my guess|here's my take|the real story)\s*(?::|is that)", "a labelled pivot (\"My read:\", \"The real story is…\")"),
    (r"(?:^|\n)\s*(?:why [\w' ]{1,30}|the (?:catch|kicker|twist|takeaway|upshot|point|bottom line)|here's (?:why|what|the thing))\s*:",
     "a labelled lead-in (\"Why it matters:\", \"The catch:\")"),
    (r"\bthat's the (?:part|number|thing|detail|bit|line|question|real \w+) (?:that matters|to (?:sit with|watch|remember|notice))",
     "a punchline frame (\"That's the number to sit with\")"),
    (r"\b(?:most|many|every|all|the) [\w ]{0,30}\bI (?:see|talk to|work with|know|meet|advise)\b",
     "claims first-hand experience the author never gave (\"most teams I talk to\"); cut it or attribute it"),
]
# What a crowd does or thinks, said as fact. The writer kept adding it ("most teams would have shipped") after the prompt
# told it not to, so it's checked here: it passes only when the sources say it too. ("More than most people expect" is fine.)
CROWD = re.compile(r"\b(?:most|every|all) (?:\w+ )?(?:teams?|coverage|companies|founders|builders|labs|vendors)\b"
                   r"(?! of (?:us|the))", re.I)
DAY = timedelta(hours=24)  # a post is about today's news: only stories from the last 24 hours
USED_DAYS = 21  # don't reuse a story that a draft from the last 3 weeks was built on


def ctx_of(config: RunnableConfig) -> llm.RunContext:
    return config["configurable"]["ctx"]


def style_guide() -> str:
    """The owner's voice, distilled from their own posts and edits. (config/style/guide.md was distilled from other
    writers' posts, and its "one sentence per line, end on a comment prompt" advice is what the owner kept editing out.)"""
    return (PROMPTS / "voice.md").read_text().strip()


# --------------------------------------------------------------------------- collect

class CollectState(TypedDict, total=False):
    items: list[dict]
    new: list[dict]
    pending: list[dict]
    scored: list[dict]
    feed_errors: list[dict]


def fetch(state: CollectState) -> CollectState:
    items, errors = fetch_all(load_json("sources.json")["feeds"])
    return {"items": items, "feed_errors": errors}


def dedupe(state: CollectState, config: RunnableConfig) -> CollectState:
    db = ctx_of(config).db
    known = db.known_urls([i["url"] for i in state["items"]])
    since = (datetime.now(timezone.utc) - DAY).isoformat()  # older stories won't be drafted, so don't score them
    return {"new": [i for i in state["items"] if i["url"] not in known], "pending": db.unscored_items(since)}


def score(state: CollectState, config: RunnableConfig) -> CollectState:
    ctx, scored = ctx_of(config), []
    new = state["new"] + state.get("pending", [])
    for start in range(0, len(new), SCORE_BATCH):
        batch = new[start:start + SCORE_BATCH]
        listing = "\n".join(json.dumps({"id": n, "source": i["source"], "title": i["title"], "summary": i["summary"][:300]},
                                       ensure_ascii=False) for n, i in enumerate(batch))
        try:
            rows = llm.call_json(ctx, "cheap", "score", prompt("score"), listing)
        except ValueError:
            rows = []  # unparseable batch: store unscored rather than fail the run
        by_id = {r.get("id"): r for r in rows if isinstance(r, dict)}
        for n, item in enumerate(batch):
            r = by_id.get(n, {})
            imp, appeal = r.get("importance"), r.get("appeal")
            scored.append({**item, "layer": r.get("layer", item.get("layer_hint")),
                           "importance": imp if isinstance(imp, int) and 1 <= imp <= 5 else None,
                           "appeal": appeal if isinstance(appeal, int) and 1 <= appeal <= 5 else None,
                           "why": r.get("why")})
    return {"scored": scored}


def store(state: CollectState, config: RunnableConfig) -> CollectState:
    ctx = ctx_of(config)
    pending = {i["url"] for i in state.get("pending", [])}
    ctx.db.insert_items([i for i in state["scored"] if i["url"] not in pending], ctx.run_id)
    ctx.db.update_scores([i for i in state["scored"] if i["url"] in pending])
    return {}


def build_collect():
    g = StateGraph(CollectState)
    for name, fn in [("fetch", fetch), ("dedupe", dedupe), ("score", score), ("store", store)]:
        g.add_node(name, fn)
    g.add_edge(START, "fetch")
    g.add_edge("fetch", "dedupe")
    g.add_edge("dedupe", "score")
    g.add_edge("score", "store")
    g.add_edge("store", END)
    return g.compile()


# --------------------------------------------------------------------------- draft

class DraftState(TypedDict, total=False):
    # inputs
    week: str
    items: list[dict]
    recent_posts: list[str]
    recent_angles: list[str]
    recent_formats: list[str]  # structures of the last few drafts, so the scout rotates
    force_format: str  # a manual run's chosen structure (draft --format NAME)
    top_posts: list[str]  # published posts the owner said did well with readers
    lessons: str          # what the owner's past decisions taught the agent (core/lessons.py)
    examples: list[dict]  # the owner's rewrites: [{"id", "draft", "post"}], newest first
    can_skip: bool        # scheduled runs: finish without a draft when no take passes the scout's take test
    skip: str             # why the scout found nothing worth posting
    learn: bool           # False in evals: don't consume the owner's queue decisions
    learned: dict
    take: str             # the owner's own one-line take, when they asked for a rewrite around it
    redraft_id: str       # rewrite this saved draft in place instead of saving a new one
    notes: bool           # written from the owner's own notes (the queue's "Write from my notes"): first person allowed
    # specialists' work
    angle: dict
    sources: list[dict]
    researched: bool
    facts: list[dict]
    context: list[str]
    drafts: list[dict]    # [{"version", "post"}]
    edit_report: dict
    fact_report: dict
    final_report: dict
    candidates: dict      # str(version) -> editor + fact-check results, for picking the best version
    # orchestration
    settings: dict
    seq: int
    work_steps: int
    calls: dict
    history: list[dict]
    next: str
    instructions: str
    finish_reason: str
    # what was saved (also what evals and the run summary read)
    post: str
    scores: dict
    critique: str
    violations: list[str]
    unsupported: list[str]
    accent: dict
    overall: float
    revisions: int
    passed: bool
    draft_id: str


def load_items(state: DraftState, config: RunnableConfig) -> DraftState:
    ctx = ctx_of(config)
    db = ctx.db
    now = datetime.now(timezone.utc)
    cfg = config["configurable"].get("settings") or settings_mod.load(db, AGENT, SPECIALISTS, PROMPTS)
    with step(ctx, AGENT, "supervisor", "work", 1, reason="load context") as s:
        # first, learn from what the owner decided since the last run (evals pass learn=False and frozen lessons)
        learned = lessons.learn(db, ctx, AGENT, AUTHOR) if state.get("learn", True) else {"read": 0}
        items = state.get("items")  # evals and redrafts inject items directly
        if not items:
            used = db.used_draft_urls((now - timedelta(days=USED_DAYS)).isoformat())
            items = [i for i in db.top_items((now - DAY).isoformat()) if i["url"] not in used]
        if not items:
            raise RuntimeError("no unused scored stories from the last 24 hours; run collect first")
        week = state.get("week") or now.date().isoformat()  # one draft per weekday: the date is the key (and the one-pager URL)
        base, n = week, 2
        while not state.get("week") and db.week_taken(week):  # never take over another post's one-pager URL
            week, n = f"{base}-{n}", n + 1
        s.summary = (f"Loaded {len(items)} stories ({sum(i.get('origin') == 'brief' for i in items)} from the AI brief)"
                     + (f"; learned from {learned['read']} of your decisions" if learned.get("read") else "")
                     + ("; rewriting around your take" if state.get("take") else ""))
        s.output = {"items": len(items), "learned": learned, "prompt_versions": {k: v.prompt_version for k, v in cfg.items()},
                    "disabled": [k for k, v in cfg.items() if not v.enabled]}
    return {"items": items, "week": week, "learned": learned, "settings": cfg,
            "recent_posts": state["recent_posts"] if "recent_posts" in state else db.approved_posts(5),
            "top_posts": state["top_posts"] if "top_posts" in state else db.top_posts(3),
            "lessons": state["lessons"] if "lessons" in state else lessons.block(db, AGENT, AUTHOR),
            "examples": state["examples"] if "examples" in state else db.voice_examples() or specialists.saved_examples(),
            "recent_angles": state["recent_angles"] if "recent_angles" in state else db.recent_angles(5),
            "recent_formats": state["recent_formats"] if "recent_formats" in state else db.recent_formats(specialists.RECENT_FORMATS),
            "seq": 1, "work_steps": 0, "calls": {}, "history": [], "drafts": [], "candidates": {}}


def guardrail_violations(post: str, source_urls: set[str], sources_text: str | None = None,
                         recent: list[str] | None = None, copy_text: str | None = None) -> list[str]:
    """Deterministic checks that run on every draft, independent of the LLM reviewers.
    Includes the humanizer skill's accent scanner, when sources are given its fact guard, and when recent posts
    are given the novelty check (same ground, same hook or same ending as one of them). copy_text, when given, is what
    the "copies a source's words" check compares against instead (a post from the owner's notes may reuse his words)."""
    v, words = drafting.common_violations(post, sources_text), len(post.split())
    for pattern, name in TEMPLATE_MOVES:
        if re.search(pattern, post, flags=re.I):
            v.append(f"template move: {name}; say it a different way or drop it")
    if sources_text and (crowd := [m for m in CROWD.findall(post) if m.lower() not in sources_text.lower()]):
        v.append(f"says what \"{crowd[0]}\" do or think, which no source says; cut it or attribute it")
    v += novelty.check(post, recent)
    if copy_from := (sources_text if copy_text is None else copy_text):
        v += [f"copies a source's words without quoting them (\"{c[:80]}…\"); say it your own way or quote it"
              for c in drafting.copied_spans(post, copy_from)[:2]]
    v += readability(post)
    if len(post) > MAX_CHARS:
        v.append(f"{len(post)} characters; the cap is {MAX_CHARS}")
    if not WORDS[0] <= words <= WORDS[1]:
        v.append(f"{words} words; keep it between {WORDS[0]} and {WORDS[1]}")
    if len(re.findall(r"(?<!\w)#\w+", post)) > MAX_HASHTAGS:
        v.append(f"more than {MAX_HASHTAGS} hashtags")
    if len(re.findall(r"^\s*(?:[-•*]|\d+[.)])\s", post, flags=re.M)) > MAX_LIST_ITEMS:
        v.append(f"more than {MAX_LIST_ITEMS} list items")
    for url in re.findall(r"https?://\S+", post):
        v.append("link in the post body (links go in the first comment)" if url.rstrip(").,") in source_urls
                 else f"link not from the sources: {url}")
    return v


def readability(post: str) -> list[str]:
    """Too many numbers or unexplained codes, or a sentence too long to take in on a phone."""
    body = re.sub(r"(?<!\w)#\w+", "", post)
    v = []
    numbers = {n.replace(",", "") for n in re.findall(r"(?<![\w.\-])\d[\d,]*(?:\.\d+)?", body)}
    if len(numbers) > MAX_NUMBERS:
        v.append(f"{len(numbers)} different numbers; keep the six or so that carry the idea and cut the rest")
    # an all-caps acronym (KDA, HBM) or a spec or code name with a digit (FP8, B200, K3); not company names (OpenAI)
    # and not amounts with a unit ($85B, 2x, 304GB)
    codes = {c for c in re.findall(r"\b[A-Za-z][A-Za-z0-9]*\b", body)
             if ((c.isupper() and len(c) >= 2) or re.search(r"\d", c))
             and c.upper() not in KNOWN_CODES}
    if len(codes) > MAX_CODES:
        v.append(f"{len(codes)} acronyms or codes ({', '.join(sorted(codes)[:6])}); keep the {MAX_CODES} or fewer the idea "
                 "needs and say in plain words what each one does")
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", body):
        if len(sentence.split()) > MAX_SENTENCE_WORDS:
            v.append(f"a {len(sentence.split())}-word sentence (\"{' '.join(sentence.split()[:8])}…\"); split it")
            break
    return v


weak_scores = drafting.weak_scores


def best(state: DraftState) -> dict | None:
    """The version to save: one that passed the final check beats one that didn't, then fact-checked beats unchecked,
    then fewest problems, then the editor's weighted score, then the more human one (core.drafting.rank). A rewrite
    that passes but reads worse than the version before it doesn't replace it."""
    on = state["settings"]["fact_checker"].enabled
    entries = [{**e, "violations": e["violations"] + e.get("fact_issues", [])
                + ([] if e.get("fact_checked") or not on else ["not fact-checked"])}
               for e in state.get("candidates", {}).values()]
    return max(entries, key=lambda e: (bool(e.get("passed_final")), bool(e.get("fact_checked")) or not on, drafting.rank(e),
                                       e.get("version") or 0)) if entries else None  # a tie goes to the rewrite: it has the fixes


def finish_node(persist: bool):
    def finish(state: DraftState, config: RunnableConfig) -> DraftState:
        ctx, seq = ctx_of(config), state["seq"] + 1
        with step(ctx, AGENT, "supervisor", "work", seq, reason=state.get("finish_reason")) as s:
            if state.get("skip") and not state.get("drafts"):
                s.summary, s.output = f"No draft today: {state['skip']}"[:300], {"skipped": state["skip"]}
                return {"post": "", "scores": {}, "violations": [], "unsupported": [], "accent": {"score": None},
                        "overall": None, "revisions": 0, "passed": False, "seq": seq, "draft_id": None}
            cur, fr = specialists.current(state), state.get("final_report") or {}
            chosen = best(state)
            passed = bool(chosen and chosen.get("passed_final"))
            if not chosen:  # the editor never ran (step limit): score what there is
                chosen = {"post": cur["post"], "scores": {}, "critique": "", "unsupported": [], "violations": [],
                          "accent": humanizer.scan(cur["post"]), "version": cur["version"]}
                chosen["overall"] = drafting.overall_score({}, chosen["accent"]["score"])
            out = {"post": chosen["post"], "scores": chosen["scores"], "critique": chosen.get("critique", ""),
                   "violations": chosen["violations"], "unsupported": chosen.get("unsupported", []), "accent": chosen["accent"],
                   "overall": chosen["overall"], "revisions": len(state["drafts"]) - 1, "passed": passed, "seq": seq}
            draft_id = None
            if persist:
                sources = [{"url": x["url"], "title": x["title"], "source": x["source"], "origin": x.get("origin", "rss"),
                            # the owner's notes exist only here, so keep them for a later rewrite or "Score my edit"
                            **({"summary": x.get("summary") or "", "body": x["body"]} if x.get("origin") == "notes" else {})}
                           for x in state["sources"]]
                draft = {"week": state["week"], "angle": state["angle"], "post_md": chosen["post"],
                         "onepager_html": "",  # posts only since 2026-10-30; old drafts keep their page
                         "sources": sources, "revisions": out["revisions"],
                         "judge_scores": {**chosen["scores"], "violations": chosen["violations"], "humanizer": chosen["accent"]["score"],
                                          "critique": out["critique"], "unsupported_claims": out["unsupported"],
                                          "overall": chosen["overall"], "passed_review": passed, "version": chosen.get("version"),
                                          "final_blockers": chosen.get("final_blockers", fr.get("blockers", [])) if not passed else [],
                                          "finish_reason": state.get("finish_reason", "")}}
                if state.get("redraft_id"):
                    ctx.db.replace_draft(state["redraft_id"], draft, ctx.run_id)
                    draft_id = state["redraft_id"]
                else:
                    draft_id = ctx.db.insert_draft(draft, ctx.run_id)
            s.summary = (f"Saved v{chosen.get('version')} for approval" if persist else f"Finished with v{chosen.get('version')}") + \
                        (" (passed every check)" if passed else " (didn't pass review: flagged in the queue)")
            s.output = {"draft_id": draft_id, "version": chosen.get("version"), "passed": passed}
        return {**out, "draft_id": draft_id}
    return finish


def build_draft(persist: bool = True):
    """persist=False (evals): nothing is saved."""
    return orchestrator.build(supervisor.TEAM, DraftState, specialists.RUNNERS, load_items, finish_node(persist))
