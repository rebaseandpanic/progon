*** Settings ***
Library        String
Suite Setup    Log    strings suite starts

*** Test Cases ***
Upper Works
    ${text}=    Convert To Upper Case    abc
    Should Be Equal    ${text}    ABC

Nested Keyword Fails
    Check Lengths    abc    4

*** Keywords ***
Check Lengths
    [Arguments]    ${text}    ${expected}
    ${length}=    Get Length    ${text}
    Should Be Equal As Integers    ${length}    ${expected}
