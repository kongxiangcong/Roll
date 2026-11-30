"""Coverage and remaining holes in one source acquisition window."""


def source_receipt(source, series, window, expected, cached, completed, failures, pending):
    covered = (set(cached) | set(completed)) & set(expected)
    remaining = set(expected) - covered
    waiting = set(pending) & remaining
    if not remaining and not failures:
        status = "obtained"
    elif covered:
        status = "partial"
    elif waiting and remaining == waiting and not failures:
        status = "not_yet_published"
    else:
        status = "fetch_failed"
    return dict(source=source, series=series, window=window, status=status,
                committed_periods=sorted(set(completed)), covered_periods=sorted(covered),
                remaining_periods=sorted(remaining), failures=failures, pending_periods=sorted(waiting))
