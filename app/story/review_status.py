"""Exact protocol aliases shared by stage parsing and assembled-report parsing."""
ALIASES={'unmet':'open','fail':'open','unresolved':'open','unfixed':'open','not_fixed':'open',
         'not_resolved':'open','pending':'open','remaining':'open','known_open':'open',
         'met':'fixed','pass':'fixed','resolved':'fixed','false positive':'false_positive'}
STATUSES={'open','fixed','false_positive','unknown'}


def finding_status(value):
    value=str(value or 'open').strip().lower()
    value=ALIASES.get(value,value)
    return value if value in STATUSES else 'unknown'
