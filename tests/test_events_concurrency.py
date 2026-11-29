"""F0 反例回归：EventStore 多线程并发 append/读取不得崩溃（十路流实测抓到的缺陷）。"""
import threading

from haneka_team.events import EventStore


def test_concurrent_appends_no_commit_race(tmp_path):
    store = EventStore(str(tmp_path / "ev.db"))
    errors = []
    N_THREADS, N_EACH = 8, 25

    def worker(tid):
        try:
            for i in range(N_EACH):
                store.append("message.created", {"sender": f"t{tid}", "text": f"m{i}"},
                             idempotency_key=f"k-{tid}-{i}")
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(N_THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, f"并发 append 抛错: {errors[:3]}"
    evs = store.since(0)
    assert len(evs) == N_THREADS * N_EACH
    assert len({e["seq"] for e in evs}) == N_THREADS * N_EACH, "seq 必须唯一连续分配"


def test_concurrent_reader_during_writes(tmp_path):
    store = EventStore(str(tmp_path / "ev.db"))
    stop = threading.Event()
    seen_errors = []

    def reader():
        try:
            while not stop.is_set():
                store.since(0)
        except Exception as e:  # noqa: BLE001
            seen_errors.append(repr(e))

    r = threading.Thread(target=reader)
    r.start()
    try:
        for i in range(200):
            store.append("message.created", {"i": i})
    finally:
        stop.set()
        r.join()
    assert not seen_errors, f"并发读抛错: {seen_errors[:3]}"
    assert len(store.since(0)) == 200


def test_idempotent_under_race(tmp_path):
    """同 key 并发提交只落一条（IntegrityError 竞争路径）。"""
    store = EventStore(str(tmp_path / "ev.db"))
    results = []

    def worker():
        results.append(store.append("message.created", {"x": 1}, idempotency_key="dup"))

    ts = [threading.Thread(target=worker) for _ in range(10)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len({r["event_id"] for r in results}) == 1
    assert len(store.since(0)) == 1
