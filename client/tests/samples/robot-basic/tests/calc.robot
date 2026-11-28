*** Settings ***
Library    ../resources/CalcLibrary.py

*** Test Cases ***
Add Works
    [Tags]    fast
    ${sum}=    Add    2    3
    Should Be Equal As Integers    ${sum}    5

Add Fails
    [Tags]    fast
    ${sum}=    Add    2    2
    Should Be Equal As Integers    ${sum}    5    two and two is not five

Divide By Zero
    Divide    1    0

Not Today
    [Tags]    slow
    Skip    not today

Own Timeout
    [Tags]    slow
    [Timeout]    1 second
    Sleep    5 seconds
