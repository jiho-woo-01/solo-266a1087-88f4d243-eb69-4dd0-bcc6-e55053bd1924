"""Upload validation covered only through the domain layer."""

import io

import pytest

from trial_review import create_app, domain


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.sqlite3"),
            "SECRET_KEY": "test-secret",
        }
    )


@pytest.fixture()
def client(app):
    return app.test_client()


def test_csv_with_bom_and_semicolons():
    raw = "﻿block;plot;weight\nB1;1;100\nB1;2;200\n".encode()
    blocks = domain.parse_weight_blocks(raw)
    assert blocks[0]["plots"][1]["weight"] == 200


def test_blank_lines_and_short_rows_are_tolerated():
    raw = b"block,plot,weight\n\nB1,1,100\nB1,2,\n\n"
    blocks = domain.parse_weight_blocks(raw)
    assert blocks[0]["complete"] is False


def test_allocation_accepts_chinese_headers_and_control_token():
    raw = "区组,小区,品种\nB1,A,对照\nB1,B,新星\n".encode()
    allocation = domain.parse_allocation(raw)
    assert allocation["A"] == {"block": "B1", "variety": "对照"}
    assert not domain.is_control(allocation["B"]["variety"])


def test_gbk_encoded_chinese_csv_is_accepted():
    raw = "区组,小区,品种\nB1,A,对照\nB1,B,新星\n".encode("gb18030")
    allocation = domain.parse_allocation(raw)
    assert domain.is_control(allocation["A"]["variety"])


def test_allocation_variety_name_with_comma_is_preserved():
    raw = 'plot,variety\nP1,"X, early"\nP2,control\n'.encode()
    allocation = domain.parse_allocation(raw)
    assert allocation["P1"]["variety"] == "X, early"


def test_zero_weights_are_complete():
    blocks = domain.parse_weight_blocks(b"block,plot,weight\nB1,P1,0\nB1,P2,0\n")
    assert blocks[0]["complete"] is True


def test_duplicate_plot_across_blocks_rejected():
    with pytest.raises(domain.ReviewError):
        domain.parse_weight_blocks(
            b"block,plot,weight\nB1,P1,1\nB1,P2,2\nB2,P1,3\nB2,P3,4\n"
        )


def test_oversized_file_rejected_by_app(client):
    client.get("/")
    with client.session_transaction() as sess:
        token = sess["_csrf"]
    big = b"block,plot,weight\n" + b"B1,P1,100\n" * 300000
    response = client.post(
        "/seal",
        data={
            "experiment": "big",
            "csrf_token": token,
            "weighing": (io.BytesIO(big), "big.csv"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 413


def test_quoted_thousands_separator_weight():
    raw = b'block,plot,weight\nB1,P1,"1,200"\nB1,P2,10\n'
    blocks = domain.parse_weight_blocks(raw)
    assert blocks[0]["plots"][0]["weight"] == 1200
