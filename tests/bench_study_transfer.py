"""离线对照。用同一虚拟环境运行 python tests/bench_study_transfer.py [源码目录]。"""
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch


def measure(size, transfer):
    periods = tuple((a * 60 + b, c * 60 + d) for (a, b), (c, d) in campus_period_times(False).values())
    locations = {f'东校区 A {n}': ('东校区', 'A', str(n)) for n in range(100, 100 + size)}
    slots = [dict(day=d, start=500, end=715, campus='东校区', building='A') for d in range(1, 8)]
    occupancy = {}
    for i, name in enumerate(locations):
        first = 1 if i < size // 2 else (3 if transfer else 5)
        occupancy[name] = {f'1-{d}': 3 << (first - 1) for d in range(1, 8)}
    snapshot = dict(locations=locations, occupancy=occupancy, clocks=(periods,), exams={},
                    updated_at='', available_weeks=[1], coverage={'东校区': [1]},
                    campuses=['东校区'], buildings={'东校区': ['A']})
    ctx = study.StudyContext(snapshot, ({}, {}, True), periods)
    expected = study.resolve_study_week(ctx, 1, slots)
    assert not expected['skipped'] and not expected['adjusted']
    assert len(expected['entries']) == (14 if transfer else 7)
    times = []
    for _ in range(11):
        start = perf_counter_ns()
        result = study.resolve_study_week(ctx, 1, slots)
        times.append((perf_counter_ns() - start) / 1e6)
        assert result == expected

    # 单独统计一次整周求解的距离计算，避免插桩影响计时。
    calls = 0
    distance = study._distance

    def counted(a, b):
        nonlocal calls
        calls += 1
        return distance(a, b)

    with patch.object(study, '_distance', counted):
        result = study.resolve_study_week(ctx, 1, slots)
        assert result == expected
    digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:16]
    return dict(scenario='transfer' if transfer else 'single', rooms=size, samples=len(times),
                median_ms=round(median(times), 3), distance_calls=calls, data_digest=digest,
                samples_ms=[round(t, 3) for t in times])


if __name__ == '__main__':
    root = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
    if not __debug__ or not (root / 'services/study_service.py').is_file():
        sys.exit('请指定项目源码目录并启用 assert')
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(root))
    cwd = Path.cwd()
    with TemporaryDirectory() as temp:
        try:
            os.chdir(temp)
            from services import study_service as study
            from services.urp_service import campus_period_times

            for transfer in (True, False):
                for size in (100, 200, 400, 800):
                    print(json.dumps(measure(size, transfer)), flush=True)
        finally:
            os.chdir(cwd)
