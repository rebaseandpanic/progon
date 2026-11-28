*** Settings ***
Suite Teardown    Fail    cleanup broke

*** Test Cases ***
Passes Before Teardown
    Should Be Equal    1    1

Skips Before Teardown
    Skip    not here
