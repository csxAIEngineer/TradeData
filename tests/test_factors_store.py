"""FactorStore 版本号与缺失判断。mock lib 对象，不连 LMDB。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from arcticdb.exceptions import NoDataFoundException

from dataprice.factors.store import TS_LIBRARY, XS_LIBRARY, FactorStore, _missing


def _panel() -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [pd.Timestamp("2024-01-02", tz="UTC"), pd.Timestamp("2024-01-03", tz="UTC")]
    )
    return pd.DataFrame({"000001.SZ": [1.0, 1.2]}, index=index)


def _store(lib) -> FactorStore:
    store = FactorStore.__new__(FactorStore)  # 跳过 __init__，不打开 Arctic
    store._libs = {XS_LIBRARY: lib, TS_LIBRARY: lib}
    return store


def test_write_returns_versioned_item_version_without_read_metadata():
    lib = Mock()
    lib.write.return_value = SimpleNamespace(version=7)
    store = _store(lib)
    assert store.write_cross_section("momentum", _panel()) == 7
    lib.write.assert_called_once()
    lib.read_metadata.assert_not_called()
    _, kwargs = lib.write.call_args
    assert kwargs["prune_previous_versions"] is False
    assert kwargs["metadata"]["layout"] == "cross_section"


def test_append_returns_versioned_item_version_without_read_metadata():
    lib = Mock()
    lib.append.return_value = SimpleNamespace(version=9)
    store = _store(lib)
    assert store.append_symbol_factors("BTC-USDT", _panel()) == 9
    lib.append.assert_called_once()
    lib.read_metadata.assert_not_called()
    _, kwargs = lib.append.call_args
    assert kwargs["prune_previous_versions"] is False
    assert kwargs["metadata"]["layout"] == "time_series"


def test_write_passes_validated_panel():
    lib = Mock()
    lib.write.return_value = SimpleNamespace(version=0)
    store = _store(lib)
    store.write_cross_section("momentum", _panel())
    panel = lib.write.call_args.args[1]
    assert panel.index.name == "exchange_ts"


def test_read_missing_symbol_raises_keyerror():
    lib = Mock()
    lib.read.side_effect = NoDataFoundException("E_SYMBOL_NOT_FOUND missing")
    store = _store(lib)
    with pytest.raises(KeyError):
        store.read_cross_section("momentum")


def test_read_returns_snapshot_version_from_item():
    lib = Mock()
    lib.read.return_value = SimpleNamespace(data=_panel(), version=3)
    store = _store(lib)
    snapshot = store.read_symbol_factors("BTC-USDT")
    assert snapshot.version == 3
    assert snapshot.layout == "time_series"


def test_read_other_errors_propagate():
    lib = Mock()
    lib.read.side_effect = RuntimeError("boom")
    store = _store(lib)
    with pytest.raises(RuntimeError, match="boom"):
        store.read_symbol_factors("BTC-USDT")


def test_missing_isinstance_primary_and_string_fallback():
    assert _missing(NoDataFoundException("missing"))

    class NoSuchThingException(Exception):
        pass

    class UnboundSomething(Exception):
        pass

    assert _missing(NoSuchThingException("x"))
    assert _missing(UnboundSomething("x"))
    assert not _missing(RuntimeError("x"))