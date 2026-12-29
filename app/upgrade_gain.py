"""
How much of an improvement a found upgrade is, for the colors on the Upgrades page.

The levels follow the scores of Dictionarry's (Profilarr) quality profiles, where each kind of improvement
has its own order of magnitude: a release group or repack is worth up to 100, an audio format hundreds,
HDR or a better encode thousands, and a better source or resolution tens of thousands or more.
"""

# (lowest score gain, level, label, what usually makes that difference)
LEVELS = (
    (100_000, 5, 'Major', 'a much better source, resolution or encode'),
    (10_000, 4, 'Significant', 'a better source or resolution'),
    (1_000, 3, 'Moderate', 'e.g. HDR, lossless audio, a better encode or streaming service'),
    (100, 2, 'Minor', 'e.g. a better audio format'),
    (0, 1, 'Negligible', 'e.g. a repack or another release group'),
)
# Releases this close in size are the same one: even adding Dolby Vision to a movie changes its size by more.
SAME_SIZE_TOLERANCE = 0.00005


def covers_current(row):
    """Whether the release replaces everything it's compared with, i.e. isn't part of a season."""
    return row.season_number is None or row.release_episodes == 'Season pack'


def is_same_release(row):
    """Whether the release is most likely the existing file(s), which the arr scores differently."""
    if not (row.current_files and row.current_size and row.release_size and covers_current(row)):
        return False
    return abs(row.release_size - row.current_size) <= row.current_size * SAME_SIZE_TOLERANCE


def is_smaller(row):
    """Whether grabbing the release would save space."""
    return bool(row.current_files and row.current_size and row.release_size and covers_current(row)
                and row.release_size < row.current_size and not is_same_release(row))


def significance(row):
    """{'level': 1 (negligible) to 5 (major), 'text'} of the score gain; None without scores to compare."""
    if not row.current_files or row.current_score is None or row.release_score is None:
        return None
    if is_same_release(row):
        return {'level': 1, 'text': 'Negligible: same size as the current file, so most likely the same release scored differently'}
    gain = row.release_score - row.current_score
    level, label, reason = next((entry[1:] for entry in LEVELS if gain >= entry[0]), LEVELS[-1][1:])
    if row.current_score < 0:
        reason = 'the current file has a format your quality profile rejects'
    return {'level': level, 'text': f'{label} upgrade: {reason}'}
