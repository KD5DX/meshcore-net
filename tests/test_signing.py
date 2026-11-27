"""Request signing against the contract's vectors (docs/contract/fixtures/signing.json):
the station's signing string, body hash, fingerprint and signature must match each vector
byte for byte."""

import json
import stat
from pathlib import Path

import pytest

from meshcore_net.signing import (KEY_HEADER, SIGNATURE_HEADER, TIME_HEADER, KeyFileError, StationKey, body_sha256,
                                  signing_string)

VECTORS = json.loads((Path(__file__).parent.parent / "docs/contract/fixtures/signing.json").read_text())
KEYS = {"station_key": VECTORS["station_key"], "stranger_key": VECTORS["stranger_key"]}


def signer_of(vector: dict) -> StationKey:
    """Each vector is signed by the station key, except the registration by a stranger."""
    name = "stranger_key" if "stranger" in vector["name"] else "station_key"
    return StationKey.from_seed(KEYS[name]["seed"])


@pytest.mark.parametrize("name", sorted(KEYS))
def test_public_key_and_fingerprint(name):
    k = StationKey.from_seed(KEYS[name]["seed"])
    assert k.public_key == KEYS[name]["public_key"]
    assert k.fingerprint == KEYS[name]["fingerprint"]


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda v: v["name"])
def test_each_vector_byte_for_byte(vector):
    body = vector["body"].encode("utf-8")
    assert body_sha256(body) == vector["body_sha256"]
    assert signing_string(vector["method"], vector["path"], vector["time"], body) == vector["signing_string"]
    headers = signer_of(vector).headers(vector["method"], vector["path"], body, int(vector["time"]))
    assert headers[SIGNATURE_HEADER] == vector["signature"]
    assert headers[TIME_HEADER] == vector["time"]
    assert headers[KEY_HEADER] == signer_of(vector).fingerprint


def test_the_vectors_cover_both_keys():
    assert {"stranger" in v["name"] for v in VECTORS["vectors"]} == {True, False}


def test_a_saved_key_loads_back_and_is_private_to_its_owner(tmp_path):
    k = StationKey.generate()
    path = tmp_path / "sub" / "station.key"
    k.save(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = StationKey.load(path)
    assert again.public_key == k.public_key
    assert again.sign(b"x") == k.sign(b"x")


def test_a_key_is_never_overwritten(tmp_path):
    path = tmp_path / "station.key"
    StationKey.generate().save(path)
    with pytest.raises(FileExistsError):
        StationKey.generate().save(path)


def test_missing_and_bad_key_files_say_what_to_do(tmp_path):
    with pytest.raises(KeyFileError, match="meshcorenet setup"):
        StationKey.load(tmp_path / "none.key")
    (tmp_path / "bad.key").write_text("not a key")
    with pytest.raises(KeyFileError, match="not a station key"):
        StationKey.load(tmp_path / "bad.key")
