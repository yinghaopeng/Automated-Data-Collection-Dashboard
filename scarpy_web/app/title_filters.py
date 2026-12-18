"""Shared, explicit title filtering for both supported platforms."""
def matches(title, required, excluded, case_sensitive=False, logic='any'):
    if logic not in ('any', 'all', 'must_have_any_and_exclude_all'):
        raise ValueError('Unsupported title-filter logic')
    source = title if case_sensitive else title.casefold()
    normalize = (lambda v: v) if case_sensitive else (lambda v: v.casefold())
    required = [str(v).strip() for v in required if str(v).strip()]
    excluded = [str(v).strip() for v in excluded if str(v).strip()]
    hits = [normalize(v) in source for v in required]
    if hits and not (all(hits) if logic == 'all' else any(hits)):
        return False, 'title_missing_must_have_keyword'
    for value in excluded:
        if normalize(value) in source:
            return False, f'title_contains_exclude_keyword:{value}'
    return True, 'ok'
