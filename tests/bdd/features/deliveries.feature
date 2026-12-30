Feature: Raw data from the source system
  A delivery passes the same gate as everything else.

  Background:
    Given all seven products are published

  Scenario: Impossible data is refused
    When the source delivers orders that were shipped before they were placed
    Then it is refused
    And readers still see the release from before

  Scenario: Missing data waits for a person
    When the source delivers a file in which one order is missing
    Then the change waits for the steward
    And readers still see the release from before
    When the steward approves and the change is sent again
    Then it is published
    And every report shows the same net revenue

  Scenario: Good data reaches every product in one release
    When the source delivers a new order, a new customer and a new supplier
    Then it is published
    And one single release changed the raw data and all products built from it
    And an independent audit finds no mistake
