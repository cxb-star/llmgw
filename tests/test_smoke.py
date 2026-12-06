def test_package_importable() -> None:
    import llmgw

    assert llmgw.__version__ == "0.1.0"
