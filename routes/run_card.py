"""Shared data for evaluation and history run cards."""
import sqlite3

from evaluator.points import calculate_points, run_score
from models.db import db


def model_display_name(model_name):
    """Resolve the model's display name from the stored upstream model_name.

    Falls back to the raw value when the model is not in the registry.
    """
    if not model_name:
        return None
    try:
        rec = db.get_model_by_model_name(model_name)
        if rec and rec.get('name'):
            return rec['name']
    except Exception:
        pass
    return model_name


def build_run_card(run_info, domain_names):
    run_id = run_info['run_id']
    total_tokens = run_info.get('total_tokens') or 0
    total_duration_ms = run_info.get('total_duration_ms') or 0
    tok_per_sec = round(total_tokens * 1000 / total_duration_ms, 1) if total_duration_ms > 0 else None

    # Leave large prompts, responses and evaluator details out of the card.
    with db._connect() as conn:
        conn.row_factory = sqlite3.Row
        individual = [dict(row) for row in conn.execute("""
            SELECT test_id, domain, level, score, status, weight, points, max_points,
                   instr(details, '"llm_error"') AS has_error
            FROM individual_test_results WHERE run_id = ? ORDER BY domain, level
        """, (run_id,))]
    by_domain = calculate_points(individual)['by_domain']
    tests = [{'id': r['test_id'], 'd': r['domain'], 'l': r['level'], 's': r['score'],
              'st': r['status'], 'e': bool(r['has_error'])} for r in individual]
    return {
        'run_id': run_id,
        'model_name': run_info.get('model_name'),
        'model_display_name': model_display_name(run_info.get('model_name')),
        'completed_at': run_info.get('completed_at') or run_info.get('started_at'),
        'by_domain': by_domain,
        'tests': tests,
        'domain_names': domain_names,
        'summary': run_info.get('summary'),
        'overall_score': run_info.get('overall_score'),
        'total_points': run_info.get('total_points'),
        'score': run_score(run_info.get('total_points')),
        'max_points': run_info.get('max_points'),
        'tests_run': run_info.get('tests_run'),
        'total_tokens': total_tokens,
        'tok_per_sec': tok_per_sec,
        'total_duration_ms': total_duration_ms,
    }
