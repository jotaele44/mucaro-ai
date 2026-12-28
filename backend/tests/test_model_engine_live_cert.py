from scripts import certify_model_engine as cert


def test_model_engine_live_markers_are_fail_closed() -> None:
    assert cert.STATUS_OK == "MODEL_ENGINE_LIVE_CERT_OK"
    assert cert.STATUS_FAILED == "MODEL_ENGINE_LIVE_CERT_FAILED"
    assert cert.STATUS_OK != cert.STATUS_FAILED
