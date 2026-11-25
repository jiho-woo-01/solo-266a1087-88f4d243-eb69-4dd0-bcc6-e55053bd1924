import io

import pytest

from trial_review import create_app
from trial_review import domain


WEIGHING = b"""block,plot,weight
B1,P1,520
B1,P2,480
B2,P3,500
B2,P4,
B3,P5,610
B3,P6,540
B4,P7,450
B4,P8,470
"""

ALLOCATION = b"""block,plot,variety
B1,P1,\xe6\x96\xb0\xe5\x93\x81
B1,P2,control
B2,P3,\xe6\x96\xb0\xe5\x93\x81
B2,P4,control
B3,P5,control
B3,P6,\xe6\x96\xb0\xe5\x93\x81
B4,P7,\xe6\x96\xb0\xe5\x93\x81
B4,P8,control
"""


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.sqlite3"),
            "SECRET_KEY": "test-secret",
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def csrf(client):
    with client.session_transaction() as sess:
        return sess.get("_csrf")


def token_from(client, path="/"):
    client.get(path)
    return csrf(client)


def seal(client, name="T1", weighing=WEIGHING):
    token = token_from(client)
    return client.post(
        "/seal",
        data={"experiment": name, "csrf_token": token, "weighing": (io.BytesIO(weighing), "w.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def review(client, experiment_id, allocation=ALLOCATION, follow=True):
    token = token_from(client, f"/experiments/{experiment_id}")
    return client.post(
        f"/experiments/{experiment_id}/review",
        data={"csrf_token": token, "allocation": (io.BytesIO(allocation), "a.csv")},
        content_type="multipart/form-data",
        follow_redirects=follow,
    )


# ---------------------------------------------------------------------------
# Domain: parsing and validation
# ---------------------------------------------------------------------------


def test_parse_weighing_marks_incomplete_block():
    blocks = domain.parse_weight_blocks(WEIGHING)
    assert [b["block"] for b in blocks] == ["B1", "B2", "B3", "B4"]
    assert [b["complete"] for b in blocks] == [True, False, True, True]


def test_weighing_requires_two_plots():
    raw = b"block,plot,weight\nB1,P1,10\n"
    with pytest.raises(domain.ReviewError):
        domain.parse_weight_blocks(raw)


def test_weighing_rejects_more_than_60_blocks():
    lines = ["block,plot,weight"]
    for i in range(61):
        lines.append(f"B{i},P{i}a,100")
        lines.append(f"B{i},P{i}b,100")
    with pytest.raises(domain.ReviewError):
        domain.parse_weight_blocks("\n".join(lines).encode())


def test_weighing_accepts_exactly_60_blocks():
    lines = ["block,plot,weight"]
    for i in range(60):
        lines.append(f"B{i},P{i}a,{100 + i}")
        lines.append(f"B{i},P{i}b,100")
    blocks = domain.parse_weight_blocks("\n".join(lines).encode())
    assert len(blocks) == 60


@pytest.mark.parametrize("value", [b"-1", b"10001", b"12.5", b"abc"])
def test_weighing_rejects_invalid_weight(value):
    raw = b"block,plot,weight\nB1,P1," + value + b"\nB1,P2,10\n"
    with pytest.raises(domain.ReviewError):
        domain.parse_weight_blocks(raw)


@pytest.mark.parametrize("value", [b"0", b"10000"])
def test_weighing_accepts_boundary_weights(value):
    raw = b"block,plot,weight\nB1,P1," + value + b"\nB1,P2,10\n"
    blocks = domain.parse_weight_blocks(raw)
    assert blocks[0]["plots"][0]["weight"] == int(value)


def test_weighing_rejects_duplicate_plot():
    raw = b"block,plot,weight\nB1,P1,10\nB1,P1,20\n"
    with pytest.raises(domain.ReviewError):
        domain.parse_weight_blocks(raw)


# ---------------------------------------------------------------------------
# Domain: review
# ---------------------------------------------------------------------------


def test_review_excludes_incomplete_and_computes_effect():
    weighing = domain.parse_weight_blocks(WEIGHING)
    allocation = domain.parse_allocation(ALLOCATION)
    result = domain.review_blocks(weighing, allocation)
    assert [b.block for b in result.excluded] == ["B2"]
    # B1: 520-480=40, B3: 540-610=-70, B4: 450-470=-20 => sum -50
    assert result.observed_abs_sum == 50
    assert result.mean_difference == domain.Decimal("-16.666667")
    assert result.total == 8  # three included blocks => 2**3
    # sign sums are +-40 +-70 +-20 -> |sum| >= 50 for 6 of the 8 patterns
    assert result.hits == 6


def test_review_rejects_two_controls():
    weighing = domain.parse_weight_blocks(b"block,plot,weight\nB1,P1,10\nB1,P2,10\n")
    allocation = domain.parse_allocation(b"plot,variety\nP1,control\nP2,control\n")
    with pytest.raises(domain.ReviewError):
        domain.review_blocks(weighing, allocation)
    two_candidates = domain.parse_allocation(b"plot,variety\nP1,a\nP2,b\n")
    with pytest.raises(domain.ReviewError):
        domain.review_blocks(weighing, two_candidates)


def test_review_rejects_missing_plot():
    weighing = domain.parse_weight_blocks(b"block,plot,weight\nB1,P1,10\nB1,P2,10\n")
    allocation = domain.parse_allocation(b"plot,variety\nP1,a\nP2,control\n")
    del allocation["P2"]
    with pytest.raises(domain.ReviewError):
        domain.review_blocks(weighing, allocation)


def test_review_does_not_check_excluded_block_allocation():
    weighing = domain.parse_weight_blocks(
        b"block,plot,weight\nB1,P1,10\nB1,P2,10\nB2,P3,\nB2,P4,10\n"
    )
    allocation = domain.parse_allocation(b"plot,variety\nP1,a\nP2,control\nP3,x\nP4,y\n")
    result = domain.review_blocks(weighing, allocation)
    assert [b.block for b in result.excluded] == ["B2"]


def test_review_rejects_block_mismatch():
    weighing = domain.parse_weight_blocks(b"block,plot,weight\nB1,P1,10\nB1,P2,10\n")
    allocation = domain.parse_allocation(
        b"block,plot,variety\nB9,P1,a\nB9,P2,control\n"
    )
    with pytest.raises(domain.ReviewError):
        domain.review_blocks(weighing, allocation)


# ---------------------------------------------------------------------------
# Domain: exact randomisation count
# ---------------------------------------------------------------------------


def brute(differences):
    from itertools import product

    threshold = abs(sum(differences))
    hits = 0
    for signs in product((1, -1), repeat=len(differences)):
        if abs(sum(s * d for s, d in zip(signs, differences))) >= threshold:
            hits += 1
    return hits


@pytest.mark.parametrize(
    "diffs",
    [
        [5],
        [-5],
        [0],
        [0, 0, 0],
        [3, -4],
        [10, 10, 10],
        [1, 2, 3, 4, 5],
        [140, 55, 20],
        [0, 7, -7],
        [2, 4, 6, 8, 10, 12],
    ],
)
def test_count_hits_matches_brute_force(diffs):
    hits, total = domain.count_hits(diffs)
    assert total == 2 ** len(diffs)
    assert hits == brute(diffs)


def test_count_hits_exact_for_sixty_blocks():
    diffs = list(range(1, 61))
    hits, total = domain.count_hits(diffs)
    assert total == 2 ** 60
    assert hits % 2 == 0
    assert 0 < hits < total
    # The observed allocation is always a hit, so hits >= 2 (sign symmetry).
    assert hits >= 2


def test_count_hits_all_tied_is_everything():
    diffs = [0] * 60
    assert domain.count_hits(diffs) == (2 ** 60, 2 ** 60)


def test_count_hits_is_scale_invariant():
    assert domain.count_hits([5, 10, 15]) == domain.count_hits([1, 2, 3])


# ---------------------------------------------------------------------------
# HTTP flow
# ---------------------------------------------------------------------------


def test_full_flow(client):
    response = seal(client)
    assert response.status_code == 200
    assert "样本已封存".encode() in response.data
    review_response = review(client, 1)
    assert review_response.status_code == 200
    body = review_response.get_data(as_text=True)
    assert "6 / 8" in body
    assert "未穷举分配表" in body
    report = client.get("/experiments/1/report.csv")
    assert report.status_code == 200
    assert b"B2" in report.data
    assert b"hits,6" in report.data


def test_seal_requires_one_complete_block(client):
    weighing = b"block,plot,weight\nB1,P1,\nB1,P2,10\nB2,P3,5\nB2,P4,\n"
    response = seal(client, weighing=weighing)
    assert "至少需要一个完整区组".encode() in response.data
    assert client.get("/experiments/1").status_code == 404


def test_seal_is_idempotent_by_experiment_name(client):
    seal(client)
    response = seal(client)  # second submission with same name
    assert "首份成功".encode() in response.data
    with client.application.app_context():
        from trial_review.app import get_db

        count = get_db().execute("SELECT COUNT(*) FROM experiments").fetchone()[0]
    assert count == 1


def test_review_failure_keeps_sealed_sample(client):
    seal(client)
    bad = b"plot,variety\nP1,a\nP2,b\n"  # two candidates, no control
    response = review(client, 1, allocation=bad)
    assert "封存样本仍保留".encode() in response.data
    # Sample still present and still un-reviewed.
    page = client.get("/experiments/1").get_data(as_text=True)
    assert "3 个区组" in page
    assert "第二步" in page
    # A valid resubmission now succeeds.
    ok = review(client, 1)
    assert "报告已封存".encode() in ok.data


def test_first_successful_report_wins(client):
    seal(client)
    review(client, 1)
    second = review(client, 1, follow=True)
    assert "首份".encode() in second.data
    with client.application.app_context():
        from trial_review.app import get_db

        rows = get_db().execute("SELECT COUNT(*) FROM reports").fetchone()[0]
        hits = get_db().execute("SELECT hits FROM reports").fetchone()[0]
    assert rows == 1
    assert hits == "6"


def test_pathological_allocation_cannot_alter_sealed_weights(client):
    seal(client)
    review(client, 1)
    with client.application.app_context():
        from trial_review.app import get_db

        before = get_db().execute("SELECT weighing_json, seal_digest FROM experiments").fetchone()
    bad = b"plot,variety\nP1,z\nP2,control\nP3,control\nP4,z\nP5,z\nP6,control\nP7,z\nP8,control\n"
    review(client, 1, allocation=bad)
    with client.application.app_context():
        from trial_review.app import get_db

        after = get_db().execute("SELECT weighing_json, seal_digest FROM experiments").fetchone()
    assert tuple(before) == tuple(after)


def test_csrf_required(client):
    response = client.post(
        "/seal",
        data={"experiment": "X", "weighing": (io.BytesIO(WEIGHING), "w.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400


def test_unknown_experiment_404(client):
    assert client.get("/experiments/999").status_code == 404


def test_concurrent_submissions_only_one_report(client, app):
    import threading

    seal(client)
    codes = []
    lock = threading.Lock()

    def submit():
        c = app.test_client()
        c.get("/")
        with c.session_transaction() as sess:
            token = sess["_csrf"]
        response = c.post(
            "/experiments/1/review",
            data={"csrf_token": token, "allocation": (io.BytesIO(ALLOCATION), "a.csv")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        with lock:
            codes.append(response.status_code)

    threads = [threading.Thread(target=submit) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert codes == [200] * 12
    with app.app_context():
        from trial_review.app import get_db

        assert get_db().execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 1


def test_report_save_failure_keeps_sample_and_allows_retry(client, app):
    seal(client)
    with app.app_context():
        from trial_review.app import get_db

        get_db().execute(
            "CREATE TRIGGER fail BEFORE INSERT ON reports "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )

    response = review(client, 1)
    assert "报告保存失败".encode() in response.data
    with app.app_context():
        from trial_review.app import get_db

        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 1
        db.execute("DROP TRIGGER fail")

    retried = review(client, 1)
    assert "报告已封存".encode() in retried.data
