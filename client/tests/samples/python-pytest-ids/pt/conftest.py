def pytest_report_header(config):
    # a banner of a plugin's own, before the tests: not one of pytest's sections after them
    return "==== the sample's own header ===="
