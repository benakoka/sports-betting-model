import pytest

from sbm.dashboard import history


@pytest.fixture(autouse=True)
def _no_real_box_score_cache(tmp_path_factory, monkeypatch):
    """Keep the app's last-5-games history off a real data/model_cache in the checkout.

    On a machine that has run the prop model, data/model_cache/nba holds this season's
    real box scores, which would add real games to every test's history.
    """
    empty = tmp_path_factory.mktemp("model_cache") / "nba"
    monkeypatch.setattr(history, "cache_dir", lambda: empty)
    history._cache.clear()
