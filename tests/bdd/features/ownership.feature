Feature: Rules hold for everybody
  Each product has one owner. Not even the owner can loosen the rules that protect its readers.

  Background:
    Given all seven products are published

  Scenario: A squad cannot change another squad's product
    When growth submits its own version of order_lines
    Then it is refused, and "ownership" is the reason given for order_lines
    And readers still see the release from before

  Scenario: A squad cannot loosen its own rules
    When growth removes the row-by-row comparison from the contract of customer_value
    Then it is refused
    And readers still see the release from before

  Scenario: A new meaning needs a person
    When growth rewrites the meaning of customer_value
    Then the change waits for the steward
    And readers still see the release from before
    When the steward approves and the change is sent again
    Then it is published
