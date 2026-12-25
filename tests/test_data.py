import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datetime import timezone, datetime
from dryrun.importer import parse_csv, group_by_day
from dryrun.sim import aggregate, Candle


def test_parse_ninjatrader_semicolon():
    text = ("20261102 090000;24000;24010;23990;24005;100\n"
            "20261102 090100;24005;24020;24000;24015;120\n")
    cs = parse_csv(text)
    assert len(cs) == 2
    assert cs[0].o == 24000 and cs[0].c == 24005
    d = datetime.fromtimestamp(cs[0].t, tz=timezone.utc)
    assert (d.year, d.month, d.day, d.hour) == (2026, 11, 2, 9)


def test_parse_headered_csv_and_dedup():
    text = ("Date,Time,Open,High,Low,Close,Volume\n"
            "2026-11-02,09:00:00,24000,24010,23990,24005,1\n"
            "2026-11-02,09:00:00,24000,24011,23990,24006,1\n"   # dup ts -> last wins
            "2026-11-02,09:01:00,24005,24020,24000,24015,1\n")
    cs = parse_csv(text)
    assert len(cs) == 2
    assert cs[0].c == 24006   # last of the duplicate kept


def test_group_by_day():
    text = ("2026-11-02 09:00:00,1,1,1,1\n"
            "2026-11-03 09:00:00,2,2,2,2\n")
    days = group_by_day(parse_csv(text))
    assert len(days) == 2


def test_aggregate_5m():
    base = 1_700_000_000 - (1_700_000_000 % 300)   # align to 5-min
    cs = [Candle(t=base + i * 60, o=100 + i, h=105 + i, l=95 + i, c=100 + i) for i in range(5)]
    agg = aggregate(cs, 5)
    assert len(agg) == 1
    a = agg[0]
    assert a.o == cs[0].o and a.c == cs[-1].c
    assert a.h == max(c.h for c in cs) and a.l == min(c.l for c in cs)


def test_aggregate_noop_for_1m():
    cs = [Candle(t=0, o=1, h=1, l=1, c=1)]
    assert aggregate(cs, 1) is cs


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_") and callable(v)]
    p = 0
    for fn in tests:
        try: fn(); p += 1
        except Exception: print("FAIL", fn.__name__); traceback.print_exc()
    print(f"\n{p}/{len(tests)} passed")
