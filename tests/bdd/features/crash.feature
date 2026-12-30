Feature: A crash harms nobody
  A release appears completely or not at all, and sending a change twice is always safe.

  Scenario Outline: A process is killed while it publishes
    Given all seven products are published
    When a process that publishes customers is killed <moment>
    Then readers see the <seen> release
    And every stored file is intact
    When the same change is sent again
    Then it is live exactly once

    Examples:
      | moment                      | seen |
      | after planning              | old  |
      | after writing its file      | old  |
      | just before the commit      | old  |
      | in the middle of the commit | old  |
      | just after the commit       | new  |
