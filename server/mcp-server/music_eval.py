"""Offline recommendation evaluation, metric calculation, and A/B benchmark harness.

Pure Python, zero third-party dependencies. Strictly separates explicit user feedback
from implicit playback signals and never fabricates metrics when data is absent.
"""

import json
import math
import time
from collections import Counter

from music_evidence import compute_candidate_relations


def _dcg_at_k(relevances, k):
    total = 0.0
    for idx, rel in enumerate(relevances[:k], start=1):
        if rel > 0:
            total += (2.0 ** rel - 1.0) / math.log2(idx + 1.0)
    return total


def evaluate_ranked_list(items, *, positive_ids=(), negative_ids=(), known_ids=(),
                         prior_exposed_ids=(), catalog_size=None, k=10):
    """Evaluate a single ranked list across ranking quality, diversity, novelty, and safety metrics."""
    top_k = list(items[:k]) if items else []
    n = len(top_k)
    if n == 0:
        return {
            "count": 0,
            "precision_at_10": None,
            "ndcg_at_10": None,
            "recall_at_k": None,
            "novelty": None,
            "catalog_coverage": 0.0,
            "intra_list_diversity": None,
            "duplicate_rate": 0.0,
            "repeat_exposure_rate": 0.0,
            "negative_feedback_rate": None,
        }

    pos_set = {int(x) for x in (positive_ids or ())}
    neg_set = {int(x) for x in (negative_ids or ())}
    known_set = {int(x) for x in (known_ids or ())}
    prior_set = {int(x) for x in (prior_exposed_ids or ())}

    ids = [int(it["id"]) for it in top_k]
    canon_ids = [
        (it.get("evidence", {}).get("song", {}).get("canonical_id")
         or it.get("canonical_id")
         or f"netease_{it['id']}")
        for it in top_k
    ]

    # Precision@K, NDCG@K, Recall@K (defined only when positive ground-truth set is non-empty).
    precision = ndcg = recall = None
    if pos_set:
        hits = sum(1 for sid in ids if sid in pos_set)
        precision = round(hits / n, 4)
        recall = round(hits / len(pos_set), 4)
        rels = [1.0 if sid in pos_set else 0.0 for sid in ids]
        ideal_rels = sorted([1.0] * min(len(pos_set), n) + [0.0] * max(0, n - len(pos_set)), reverse=True)
        idcg = _dcg_at_k(ideal_rels, k)
        ndcg = round(_dcg_at_k(rels, k) / idcg, 4) if idcg > 0 else 0.0

    # Negative rate over known negative set (when non-empty).
    neg_rate = round(sum(1 for sid in ids if sid in neg_set) / n, 4) if neg_set else None

    # Novelty: fraction of recommended items not in known_ids and not familiar_artist.
    novel_count = sum(
        1 for it in top_k
        if int(it["id"]) not in known_set and not it.get("familiar_artist")
    )
    novelty = round(novel_count / n, 4)

    # Duplicate rate (canonical or exact ID duplicates within the list).
    unique_canon = len(set(canon_ids))
    duplicate_rate = round((n - unique_canon) / n, 4)

    # Repeat exposure rate (against prior_exposed_ids).
    repeat_exposure_rate = round(sum(1 for sid in ids if sid in prior_set) / n, 4)

    # Catalog coverage (unique tracks / catalog_size when provided, else unique / n).
    denom = max(1, int(catalog_size)) if catalog_size else n
    catalog_coverage = round(len(set(ids)) / denom, 4)

    # Intra-list diversity from pairwise musical similarity.
    _, rel_summary = compute_candidate_relations(top_k, top_k=3)
    ild = rel_summary.get("intra_list_diversity", 1.0)

    return {
        "count": n,
        "precision_at_10": precision,
        "ndcg_at_10": ndcg,
        "recall_at_k": recall,
        "novelty": novelty,
        "catalog_coverage": catalog_coverage,
        "intra_list_diversity": ild,
        "duplicate_rate": duplicate_rate,
        "repeat_exposure_rate": repeat_exposure_rate,
        "negative_feedback_rate": neg_rate,
    }


def evaluate_offline_history(state, owner, *, now=None):
    """Compute all 11 offline recommendation metrics & strategy variant comparison from SQLite ledger.

    Strictly distinguishes explicit feedback (ratings/love/like/dislike/veto) from implicit playback
    (complete/skip/save). Returns None for metrics without real supporting rows.
    """
    owner = str(owner)
    now = float(time.time() if now is None else now)

    with state.connect(create=False) as conn:
        if conn is None:
            return _empty_offline_report()

        fb_rows = conn.execute("""
            SELECT id, created_at, action, song_id, weight, rating, origin, event_origin,
                   request_id, impression_id, styles_json, source
            FROM rec_feedback WHERE owner = ? ORDER BY created_at ASC, id ASC
        """, (owner,)).fetchall()
        imp_rows = conn.execute("""
            SELECT song_id, last_shown_at, shown_count, converted, exposure_kind, styles
            FROM rec_impressions WHERE owner = ? AND exposure_kind = 'primary'
            ORDER BY last_shown_at DESC
        """, (owner,)).fetchall()
        batch_rows = conn.execute("""
            SELECT request_id, batch_id, created_at, algorithm_version, strategy_variant,
                   candidate_count, delivered_count
            FROM rec_batches WHERE owner = ? ORDER BY created_at DESC
        """, (owner,)).fetchall()
        exp_rows = conn.execute("""
            SELECT impression_id, request_id, song_id, canonical_id, stage, rank_pos, tier, final_score, created_at
            FROM rec_exposure_events WHERE owner = ? ORDER BY created_at DESC
        """, (owner,)).fetchall()

    # Separate explicit vs implicit feedback strictly; resolve latest explicit feedback per song (honoring unblock)!
    explicit_fb = [r for r in fb_rows if r["origin"] == "explicit" and r["action"] not in ("unblock", "delivered", "impression", "audition")]
    implicit_fb = [r for r in fb_rows if r["origin"] != "explicit" and r["action"] not in ("unblock", "delivered", "impression", "audition")]

    latest_explicit_by_song = {}
    for r in fb_rows:
        if r["origin"] != "explicit" or not r["song_id"] or r["action"] in ("delivered", "impression", "audition"):
            continue
        sid_s = str(r["song_id"])
        if r["action"] == "unblock":
            latest_explicit_by_song.pop(sid_s, None)
        else:
            latest_explicit_by_song[sid_s] = r
    exp_pos_songs = {
        sid for sid, r in latest_explicit_by_song.items()
        if float(r["weight"] or 0) > 0.3 or (r["rating"] is not None and int(r["rating"]) >= 4)
    }
    exp_neg_songs = {
        sid for sid, r in latest_explicit_by_song.items()
        if sid not in exp_pos_songs and (float(r["weight"] or 0) < -0.3 or (r["rating"] is not None and int(r["rating"]) <= 2))
    }
    save_songs = {
        str(r["song_id"]) for r in fb_rows
        if r["song_id"] and (r["action"] == "save" or r["event_origin"] == "user_save")
    }
    skip_songs = {
        str(r["song_id"]) for r in fb_rows
        if r["song_id"] and (r["action"] == "skip" or r["event_origin"] == "user_skip")
    }
    complete_songs = {
        str(r["song_id"]) for r in fb_rows
        if r["song_id"] and (r["action"] == "complete" or r["event_origin"] in ("user_complete", "user_repeat"))
    }

    # Delivered exposures (prefer v5 rec_exposure_events; fallback to legacy rec_impressions).
    delivered_events = [r for r in exp_rows if r["stage"] != "candidate"]
    candidate_events = [r for r in exp_rows if r["stage"] == "candidate"]

    delivered_by_req = {}
    for ev in delivered_events:
        delivered_by_req.setdefault(ev["request_id"], []).append(ev)

    # Batch-level Precision@10, NDCG@10, Recall@K, Duplicate Rate, Intra-List Diversity (where batches exist).
    p10_vals, ndcg10_vals, recall_vals, dup_vals = [], [], [], []
    if delivered_by_req:
        for req_id, evs in delivered_by_req.items():
            evs_sorted = sorted(evs, key=lambda r: (r["rank_pos"] if r["rank_pos"] is not None else 999, r["impression_id"]))
            top10 = evs_sorted[:10]
            canons = [r["canonical_id"] or f"netease_{r['song_id']}" for r in top10]
            if top10:
                dup_vals.append((len(top10) - len(set(canons))) / len(top10))
            rated_in_batch = [r for r in top10 if str(r["song_id"]) in exp_pos_songs or str(r["song_id"]) in exp_neg_songs]
            if rated_in_batch:
                hits = sum(1 for r in top10 if str(r["song_id"]) in exp_pos_songs)
                p10_vals.append(hits / len(rated_in_batch))
                rels = [1.0 if str(r["song_id"]) in exp_pos_songs else 0.0 for r in top10]
                ideal_hits = min(len(top10), max(hits, len(exp_pos_songs)))
                idcg = _dcg_at_k([1.0] * ideal_hits, 10)
                ndcg10_vals.append(_dcg_at_k(rels, 10) / idcg if idcg > 0 else 0.0)
                if exp_pos_songs:
                    recall_vals.append(min(1.0, hits / len(exp_pos_songs)))

    # Fallback global Precision/NDCG/Recall from deduplicated explicit rated history if no v5 batches have ratings yet.
    if not p10_vals and explicit_fb:
        seen_recent = set()
        recent_rated = []
        for r in reversed(explicit_fb):
            sid = str(r["song_id"]) if r["song_id"] else ""
            if sid and sid not in seen_recent:
                seen_recent.add(sid)
                recent_rated.append(r)
                if len(recent_rated) >= 10:
                    break
        if recent_rated:
            hits = sum(1 for r in recent_rated if str(r["song_id"]) in exp_pos_songs)
            p10_vals.append(hits / len(recent_rated))
            rels = [1.0 if str(r["song_id"]) in exp_pos_songs else 0.0 for r in recent_rated]
            idcg = _dcg_at_k([1.0] * min(10, len(exp_pos_songs)), 10)
            ndcg10_vals.append(_dcg_at_k(rels, 10) / idcg if idcg > 0 else 0.0)
            if exp_pos_songs:
                recall_vals.append(min(1.0, hits / len(exp_pos_songs)))

    total_delivered = len(delivered_events) if delivered_events else len(imp_rows)
    unique_delivered_songs = len({str(r["song_id"]) for r in delivered_events}) if delivered_events else len(imp_rows)
    total_universe = len({str(r["song_id"]) for r in exp_rows}) if exp_rows else max(unique_delivered_songs, 1)

    # Repeat exposure rate + 4-state breakdown so unrated repeats, audited repeats, liked repeats & disliked repeats never mix!
    repeat_breakdown = {
        "unrated_unplayed_repeated": 0,
        "audited_unrated_repeated": 0,
        "liked_repeated": 0,
        "disliked_repeated": 0,
    }
    stage_distribution = Counter(str(r["stage"]) for r in exp_rows)
    if delivered_events:
        song_seen = Counter(str(r["song_id"]) for r in delivered_events)
        repeated_events = sum(cnt - 1 for cnt in song_seen.values() if cnt > 1)
        repeat_exposure_rate = round(repeated_events / len(delivered_events), 4)
        imp_conv_by_song = {str(r["song_id"]): int(r["converted"] or 0) for r in imp_rows}
        for sid, cnt in song_seen.items():
            if cnt <= 1:
                continue
            conv = imp_conv_by_song.get(sid, 0)
            if sid in exp_pos_songs or conv == 1:
                repeat_breakdown["liked_repeated"] += 1
            elif sid in exp_neg_songs or conv == -1:
                repeat_breakdown["disliked_repeated"] += 1
            elif conv == 2:
                repeat_breakdown["audited_unrated_repeated"] += 1
            else:
                repeat_breakdown["unrated_unplayed_repeated"] += 1
    elif imp_rows:
        repeat_exposure_rate = round(
            sum(1 for r in imp_rows if int(r["shown_count"] or 0) > 1) / len(imp_rows), 4
        )
        for r in imp_rows:
            if int(r["shown_count"] or 0) <= 1:
                continue
            sid = str(r["song_id"])
            conv = int(r["converted"] or 0)
            if sid in exp_pos_songs or conv == 1:
                repeat_breakdown["liked_repeated"] += 1
            elif sid in exp_neg_songs or conv == -1:
                repeat_breakdown["disliked_repeated"] += 1
            elif conv == 2:
                repeat_breakdown["audited_unrated_repeated"] += 1
            else:
                repeat_breakdown["unrated_unplayed_repeated"] += 1
    else:
        repeat_exposure_rate = None

    # Catalog coverage (delivered unique tracks / total candidate universe, plus unique styles surfaced).
    style_families = set()
    for r in imp_rows:
        try:
            sts = json.loads(r["styles"] or "[]")
        except (TypeError, ValueError):
            sts = []
        for st in sts:
            if isinstance(st, str) and st.strip():
                style_families.add(st.split("-", 1)[0].strip().casefold())
    catalog_coverage = round(unique_delivered_songs / total_universe, 4) if total_delivered else None

    # Novelty (fraction of delivered events in adjacent/wildcard tiers when tracked, else unique/total delivered).
    if delivered_events:
        novel_evs = sum(1 for r in delivered_events if (r["tier"] or "") in ("adjacent", "wildcard"))
        novelty = round(novel_evs / len(delivered_events), 4)
    else:
        novelty = None

    # Negative feedback rate (EXPLICIT ONLY, never conflating implicit skips or completions!).
    exp_neg_count = sum(1 for r in explicit_fb if float(r["weight"] or 0) < -0.3)
    negative_feedback_rate = round(exp_neg_count / len(explicit_fb), 4) if explicit_fb else None

    # Implicit behavioral rates (strictly separated from explicit preferences!).
    delivered_song_set = (
        {str(r["song_id"]) for r in delivered_events} if delivered_events else {str(r["song_id"]) for r in imp_rows}
    )
    scoped_skips = (skip_songs & delivered_song_set) if delivered_song_set else skip_songs
    scoped_completes = (complete_songs & delivered_song_set) if delivered_song_set else complete_songs
    delivered_saves = (save_songs & delivered_song_set) if delivered_song_set else save_songs
    played_or_audited = len(
        scoped_completes | scoped_skips | delivered_saves
        | {str(r["song_id"]) for r in imp_rows if int(r["converted"] or 0) == 2}
    )
    skip_rate = round(len(scoped_skips) / max(1, played_or_audited), 4) if played_or_audited else None
    save_rate = round(min(1.0, len(delivered_saves) / max(1, unique_delivered_songs)), 4) if unique_delivered_songs else None

    # Duplicate rate
    duplicate_rate = round(sum(dup_vals) / len(dup_vals), 4) if dup_vals else (0.0 if total_delivered else None)

    # Intra-list diversity estimated from style-family entropy across delivered impressions when pairs unavailable.
    ild = None
    if imp_rows:
        fam_counts = Counter()
        for r in imp_rows[:100]:
            try:
                sts = json.loads(r["styles"] or "[]")
            except (TypeError, ValueError):
                sts = []
            if sts and isinstance(sts[0], str):
                fam_counts[sts[0].split("-", 1)[0].strip().casefold()] += 1
        total_f = sum(fam_counts.values())
        if total_f >= 2:
            # Gini-Simpson diversity index (probability two random delivered tracks differ in style family).
            ild = round(1.0 - sum((c / total_f) ** 2 for c in fam_counts.values()), 4)

    # Strategy variant comparison (mcp_raw vs llm_reranked vs llm_curated).
    variant_comparison = _compare_strategy_variants(batch_rows, delivered_by_req, fb_rows)

    exp_neutral_songs = {
        str(r["song_id"]) for r in explicit_fb
        if r["song_id"] and str(r["song_id"]) not in exp_pos_songs and str(r["song_id"]) not in exp_neg_songs
    }
    pos_vs_neg_denom = len(exp_pos_songs | exp_neg_songs)
    exp_pos_events = sum(1 for r in explicit_fb if float(r["weight"] or 0) > 0.3)

    return {
        "metrics": {
            "precision_at_10": round(sum(p10_vals) / len(p10_vals), 4) if p10_vals else None,
            "ndcg_at_10": round(sum(ndcg10_vals) / len(ndcg10_vals), 4) if ndcg10_vals else None,
            "recall_at_k": round(sum(recall_vals) / len(recall_vals), 4) if recall_vals else None,
            "novelty": novelty,
            "catalog_coverage": catalog_coverage,
            "intra_list_diversity": ild,
            "duplicate_rate": duplicate_rate,
            "repeat_exposure_rate": repeat_exposure_rate,
            "negative_feedback_rate": negative_feedback_rate,
            "skip_rate": skip_rate,
            "save_rate": save_rate,
        },
        "explicit_summary": {
            "total_events": len(explicit_fb),
            "positive_songs": len(exp_pos_songs),
            "neutral_songs": len(exp_neutral_songs),
            "negative_songs": len(exp_neg_songs),
            "hit_rate": round(len(exp_pos_songs) / pos_vs_neg_denom, 4) if pos_vs_neg_denom else None,
            "hit_rate_of_all_explicit": round(exp_pos_events / len(explicit_fb), 4) if explicit_fb else None,
            "negative_rate": negative_feedback_rate,
            "definitions": {
                "hit_rate": f"positive_songs / (positive_songs + negative_songs) = {len(exp_pos_songs)}/{pos_vs_neg_denom} (excludes neutral 'okay')",
                "hit_rate_of_all_explicit": f"positive_explicit_events / total_explicit_events = {exp_pos_events}/{len(explicit_fb)} (includes neutral 'okay')",
                "negative_rate": f"negative_explicit_events / total_explicit_events = {exp_neg_count}/{len(explicit_fb)}",
            },
        },
        "implicit_summary": {
            "total_events": len(implicit_fb),
            "completed_songs": len(complete_songs),
            "skipped_songs": len(skip_songs),
            "saved_songs": len(save_songs),
            "note": "Implicit completions are tracked separately and never equated to explicit user 'like/love'.",
        },
        "repeat_exposure_breakdown": repeat_breakdown,
        "stage_distribution": dict(stage_distribution),
        "coverage_details": {
            "delivered_events": total_delivered,
            "candidate_events": len(candidate_events),
            "unique_delivered_songs": unique_delivered_songs,
            "unique_style_families": len(style_families),
            "recorded_batches": len(batch_rows),
        },
        "strategy_variant_comparison": variant_comparison,
        "evaluated_at": int(round(now)),
    }


def _empty_offline_report():
    return {
        "metrics": {
            "precision_at_10": None,
            "ndcg_at_10": None,
            "recall_at_k": None,
            "novelty": None,
            "catalog_coverage": None,
            "intra_list_diversity": None,
            "duplicate_rate": None,
            "repeat_exposure_rate": None,
            "negative_feedback_rate": None,
            "skip_rate": None,
            "save_rate": None,
        },
        "explicit_summary": {
            "total_events": 0,
            "positive_songs": 0,
            "neutral_songs": 0,
            "negative_songs": 0,
            "hit_rate": None,
            "hit_rate_of_all_explicit": None,
            "negative_rate": None,
            "definitions": {
                "hit_rate": "positive_songs / (positive_songs + negative_songs) = 0/0 (excludes neutral 'okay')",
                "hit_rate_of_all_explicit": "positive_explicit_events / total_explicit_events = 0/0 (includes neutral 'okay')",
                "negative_rate": "negative_explicit_events / total_explicit_events = 0/0",
            },
        },
        "implicit_summary": {
            "total_events": 0,
            "completed_songs": 0,
            "skipped_songs": 0,
            "saved_songs": 0,
            "note": "Implicit completions are tracked separately and never equated to explicit user 'like/love'.",
        },
        "repeat_exposure_breakdown": {
            "unrated_unplayed_repeated": 0,
            "audited_unrated_repeated": 0,
            "liked_repeated": 0,
            "disliked_repeated": 0,
        },
        "stage_distribution": {},
        "coverage_details": {
            "delivered_events": 0,
            "candidate_events": 0,
            "unique_delivered_songs": 0,
            "unique_style_families": 0,
            "recorded_batches": 0,
        },
        "strategy_variant_comparison": {},
        "evaluated_at": int(round(time.time())),
    }


def _compare_strategy_variants(batch_rows, delivered_by_req, fb_rows):
    """Compare real batches tagged as mcp_raw vs llm_reranked vs llm_curated."""
    if not batch_rows:
        return {}
    fb_by_req = {}
    fb_by_song = {}
    for r in fb_rows:
        if r["origin"] != "explicit" or r["action"] in ("unblock", "delivered", "impression", "audition"):
            continue
        if r["request_id"]:
            fb_by_req.setdefault(r["request_id"], []).append(r)
        if r["song_id"]:
            fb_by_song.setdefault(str(r["song_id"]), []).append(r)

    # Map unlinked feedback (request_id IS NULL) to the single most recent preceding batch that delivered that song!
    batches_chron = sorted(batch_rows, key=lambda r: float(r["created_at"]))
    batch_song_sets = {
        b["request_id"]: {str(e["song_id"]) for e in delivered_by_req.get(b["request_id"], ())}
        for b in batches_chron
    }
    inferred_fb_by_req = {}
    for r in fb_rows:
        if r["origin"] != "explicit" or r["action"] in ("unblock", "delivered", "impression", "audition"):
            continue
        if r["request_id"] or not r["song_id"]:
            continue
        sid_s = str(r["song_id"])
        fb_ts = float(r["created_at"])
        matched_req = None
        for b in reversed(batches_chron):
            if float(b["created_at"]) <= fb_ts + 60.0 and sid_s in batch_song_sets.get(b["request_id"], ()):
                matched_req = b["request_id"]
                break
        if matched_req is not None:
            inferred_fb_by_req.setdefault(matched_req, []).append(r)

    buckets = {}
    for b in batch_rows:
        variant = b["strategy_variant"] or "mcp_raw"
        agg = buckets.setdefault(variant, {
            "batches": 0, "delivered": 0, "rated": 0, "positive": 0, "negative": 0,
            "novel_delivered": 0,
        })
        agg["batches"] += 1
        evs = delivered_by_req.get(b["request_id"], [])
        agg["delivered"] += len(evs) or int(b["delivered_count"] or 0)
        agg["novel_delivered"] += sum(1 for e in evs if (e["tier"] or "") in ("adjacent", "wildcard"))
        linked_fb = list(fb_by_req.get(b["request_id"], ()))
        if not linked_fb:
            linked_fb = list(inferred_fb_by_req.get(b["request_id"], ()))
        for fr in linked_fb:
            agg["rated"] += 1
            if float(fr["weight"] or 0) > 0.3:
                agg["positive"] += 1
            elif float(fr["weight"] or 0) < -0.3:
                agg["negative"] += 1

    out = {}
    for variant, agg in buckets.items():
        out[variant] = {
            "batches": agg["batches"],
            "delivered": agg["delivered"],
            "rated": agg["rated"],
            "positive_rate": round(agg["positive"] / agg["rated"], 4) if agg["rated"] else None,
            "negative_rate": round(agg["negative"] / agg["rated"], 4) if agg["rated"] else None,
            "novelty_share": round(agg["novel_delivered"] / agg["delivered"], 4) if agg["delivered"] else None,
        }
    return out


def compare_ab_runs(*, baseline_name, baseline_items, candidate_name, candidate_items,
                    positive_ids=(), negative_ids=(), known_ids=(), prior_exposed_ids=(),
                    catalog_size=None, k=10):
    """Compare two recommendation runs on identical ground truth, reporting deltas and regressions."""
    base_m = evaluate_ranked_list(
        baseline_items, positive_ids=positive_ids, negative_ids=negative_ids,
        known_ids=known_ids, prior_exposed_ids=prior_exposed_ids,
        catalog_size=catalog_size, k=k,
    )
    cand_m = evaluate_ranked_list(
        candidate_items, positive_ids=positive_ids, negative_ids=negative_ids,
        known_ids=known_ids, prior_exposed_ids=prior_exposed_ids,
        catalog_size=catalog_size, k=k,
    )
    higher_is_better = {
        "precision_at_10", "ndcg_at_10", "recall_at_k", "novelty", "catalog_coverage", "intra_list_diversity",
    }
    lower_is_better = {"duplicate_rate", "repeat_exposure_rate", "negative_feedback_rate"}

    deltas = {}
    regressions = []
    improvements = []
    for key in (*sorted(higher_is_better), *sorted(lower_is_better)):
        bv, cv = base_m.get(key), cand_m.get(key)
        if bv is None or cv is None:
            deltas[key] = None
            continue
        delta = round(cv - bv, 4)
        deltas[key] = delta
        if key in higher_is_better:
            if delta < -0.02:
                regressions.append({"metric": key, "baseline": bv, "candidate": cv, "delta": delta})
            elif delta > 0.02:
                improvements.append({"metric": key, "baseline": bv, "candidate": cv, "delta": delta})
        elif key in lower_is_better:
            if delta > 0.02:
                regressions.append({"metric": key, "baseline": bv, "candidate": cv, "delta": delta})
            elif delta < -0.02:
                improvements.append({"metric": key, "baseline": bv, "candidate": cv, "delta": delta})

    return {
        "baseline": {"name": baseline_name, "metrics": base_m},
        "candidate": {"name": candidate_name, "metrics": cand_m},
        "deltas": deltas,
        "improvements": improvements,
        "regressions": regressions,
    }


def evaluate_four_arm_experiment(arms, *, positive_ids=(), negative_ids=(), known_ids=(),
                                 prior_exposed_ids=(), catalog_size=None, k=10,
                                 min_rated_per_arm=20):
    """Controlled 4-arm experiment evaluator (A: v3_raw, B: v4_raw, C: v4_llm_reranked, D: v4_llm_curated).

    Requires identical candidate universe & explicit ground-truth feedback across arms.
    Never simulates LLM judgments — C and D must come from real calling-agent outputs or remain 'pending'.
    Automatically marks 'insufficient_samples' whenever rated overlap < min_rated_per_arm.
    """
    pos_set = {int(x) for x in (positive_ids or ())}
    neg_set = {int(x) for x in (negative_ids or ())}
    rated_universe = pos_set | neg_set

    arm_order = ("A_v3_raw", "B_v4_raw", "C_v4_llm_reranked", "D_v4_llm_curated")
    arm_results = {}
    for arm_key in arm_order:
        spec = (arms or {}).get(arm_key)
        if not spec or not spec.get("items"):
            arm_results[arm_key] = {
                "status": "pending_real_agent_output" if arm_key.startswith(("C_", "D_")) else "not_run",
                "source_agent": spec.get("source_agent") if isinstance(spec, dict) else None,
                "rated_in_topk": 0,
                "sample_sufficiency": "insufficient_samples",
                "metrics": None,
            }
            continue
        items = list(spec["items"])
        topk_ids = [int(it["id"]) for it in items[:k]]
        rated_in_topk = sum(1 for sid in topk_ids if sid in rated_universe)
        metrics = evaluate_ranked_list(
            items, positive_ids=pos_set, negative_ids=neg_set,
            known_ids=known_ids, prior_exposed_ids=prior_exposed_ids,
            catalog_size=catalog_size, k=k,
        )
        # Separate ranking quality vs composition quality clearly.
        arm_results[arm_key] = {
            "status": "evaluated",
            "source_agent": spec.get("source_agent"),
            "is_real_agent_output": bool(spec.get("is_real_agent_output", not arm_key.startswith(("A_", "B_")))),
            "rejected_count": len(spec.get("rejected") or ()),
            "rated_in_topk": rated_in_topk,
            "sample_sufficiency": ("sufficient" if rated_in_topk >= min_rated_per_arm else "insufficient_samples"),
            "ranking_metrics": {
                "precision_at_10": metrics["precision_at_10"],
                "ndcg_at_10": metrics["ndcg_at_10"],
                "recall_at_k": metrics["recall_at_k"],
                "negative_feedback_rate": metrics["negative_feedback_rate"],
            },
            "composition_metrics": {
                "intra_list_diversity": metrics["intra_list_diversity"],
                "novelty": metrics["novelty"],
                "duplicate_rate": metrics["duplicate_rate"],
                "repeat_exposure_rate": metrics["repeat_exposure_rate"],
                "catalog_coverage": metrics["catalog_coverage"],
            },
            "metrics": metrics,
        }

    def _pair_delta(base_k, cand_k):
        b = arm_results.get(base_k, {}).get("metrics")
        c = arm_results.get(cand_k, {}).get("metrics")
        if not b or not c:
            return None
        out = {}
        for m in ("precision_at_10", "ndcg_at_10", "recall_at_k", "negative_feedback_rate",
                  "intra_list_diversity", "novelty", "duplicate_rate", "repeat_exposure_rate"):
            bv, cv = b.get(m), c.get(m)
            out[m] = round(cv - bv, 4) if (bv is not None and cv is not None) else None
        return out

    return {
        "k": k,
        "ground_truth_counts": {
            "positive": len(pos_set),
            "negative": len(neg_set),
            "total_rated": len(rated_universe),
        },
        "min_rated_per_arm_for_significance": min_rated_per_arm,
        "arms": arm_results,
        "comparisons": {
            "B_vs_A_pure_algorithm_delta": _pair_delta("A_v3_raw", "B_v4_raw"),
            "C_vs_B_llm_rerank_delta": _pair_delta("B_v4_raw", "C_v4_llm_reranked"),
            "D_vs_B_llm_curate_delta": _pair_delta("B_v4_raw", "D_v4_llm_curated"),
            "D_vs_C_curation_beyond_rerank_delta": _pair_delta("C_v4_llm_reranked", "D_v4_llm_curated"),
        },
    }
