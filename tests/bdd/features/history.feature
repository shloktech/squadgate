Feature: History stays readable
  Releases are never changed or deleted, and history only moves forward.

  Background:
    Given all seven products are published
    And somebody has written down the number of customers and the live release

  Scenario: An old release gives the same answer as on its first day
    When the source delivers a new order, a new customer and a new supplier
    Then the live release has one customer more
    But the old release still has the number that was written down

  Scenario: A product returns to an older version
    Given core has published an edit of customers
    When core brings back the version of customers that was written down
    Then it is published as a new release
    And the edit is gone, but still part of the history
