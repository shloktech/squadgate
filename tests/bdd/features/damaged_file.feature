Feature: A damaged file is never read
  An error is better than a wrong number.

  Scenario: Somebody alters a stored file
    Given all seven products are published
    When one byte in the file of customers is changed on disk
    Then asking for customers gives an error, not a number
    And nothing can be built on customers
    When the steward repairs the warehouse
    Then customers holds the same rows as before
    And every report shows the same net revenue
    And an independent audit finds no mistake
