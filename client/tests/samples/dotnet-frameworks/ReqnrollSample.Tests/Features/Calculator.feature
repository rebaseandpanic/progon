Feature: Calculator

Scenario: Add two numbers
  Given the numbers 1 and 2
  When they are added
  Then the result is 3

Scenario: Add wrongly
  Given the numbers 2 and 2
  When they are added
  Then the result is 5

@ignore
Scenario: Not today
  Given the numbers 1 and 1
  When they are added
  Then the result is 2

Scenario Outline: Divide
  Given the numbers <a> and <b>
  When they are divided
  Then the result is <result>

Examples:
  | a | b | result |
  | 2 | 1 | 2      |
  | 4 | 2 | 3      |

Scenario: A step nobody wrote
  Given a step nobody wrote
