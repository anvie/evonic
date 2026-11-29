"""Manifest variables of a model chain, shared by skills and plugins.

A ``model_chain`` variable holds the main model id; its ordered fallbacks live in a companion ``model_list``
variable (``fallbacks_var``, usually ``hidden``), optionally mirrored into a single-model string variable
(``legacy_fallback_var``) for older readers. The settings pages edit them together with the ModelChain component
(static/js/model-chain.js), so what is stored is always consistent:

  * an empty main model carries no fallbacks of its own (the owner then follows the global chain),
  * fallbacks never repeat the main model and are capped at ``fallbacks``,
  * the legacy variable mirrors the first fallback.
"""

import json
from typing import Any, Dict, Iterable, List, Optional


def parse_model_list(value) -> List[str]:
    """Coerce a stored/submitted model list (list or JSON text) to unique ids."""
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        parsed = json.loads(text)
    else:
        parsed = value
    if parsed is None:
        return []
    if not isinstance(parsed, list):
        raise ValueError('expected a list of model ids')
    out: List[str] = []
    for item in parsed:
        item = str(item or '').strip()
        if item and item not in out:
            out.append(item)
    return out


def check_model_list(value, var_def: Dict[str, Any]) -> List[str]:
    """A submitted ``model_list`` value, within the variable's ``max_items``; raises ValueError when it is not."""
    ids = parse_model_list(value)
    limit = int(var_def.get('max_items') or 0)
    if limit and len(ids) > limit:
        raise ValueError(f'at most {limit} models')
    return ids


def read_legacy_chain(variables: Iterable[Dict[str, Any]], config: Dict[str, Any],
                      has_stored: 'callable') -> None:
    """A chain saved before its fallback list existed reads its single legacy fallback as a one-entry chain.

    ``has_stored(name)`` says whether a variable has a stored value of its own (the list variable is left alone then,
    even when it is empty: that is a chain that was cleared).
    """
    for v in variables:
        if v.get('type') != 'model_chain':
            continue
        list_var, legacy_var = v.get('fallbacks_var'), v.get('legacy_fallback_var')
        if (list_var and legacy_var and not config.get(list_var)
                and not has_stored(list_var) and config.get(legacy_var)):
            config[list_var] = [config[legacy_var]]


def normalize_chains(variables: Iterable[Dict[str, Any]], clean: Dict[str, Any]) -> None:
    """Make the submitted values of every model chain among them consistent (in place, see the module docs)."""
    var_map = {v['name']: v for v in variables}
    for var_def in var_map.values():
        if var_def.get('type') != 'model_chain' or var_def['name'] not in clean:
            continue
        list_var: Optional[str] = var_def.get('fallbacks_var')
        legacy_var: Optional[str] = var_def.get('legacy_fallback_var')
        if not list_var or list_var not in var_map:
            continue
        main_id = clean[var_def['name']]
        ids = clean.get(list_var, [])
        ids = [] if not main_id else [i for i in ids if i != main_id]
        cap = int(var_def.get('fallbacks') or 0)
        clean[list_var] = ids[:cap] if cap else ids
        if legacy_var and legacy_var in var_map:
            clean[legacy_var] = clean[list_var][0] if clean[list_var] else ''
