Feature: Nobody loses work without noticing
  Every draft remembers the version its author was looking at.

  Scenario: Two people edit the same product
    Given all seven products are published
    And Alice and Bob have both opened the live version of supplier_margin
    When Alice publishes her edit
    And Bob publishes his edit without having seen hers
    Then Bob is told that somebody else was first
    And Alice's edit is live
    When Bob opens the live version again and adds his edit
    Then Bob's edit is live
    And Alice's edit is live
