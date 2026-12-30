Feature: A shared definition changes everywhere at once
  Core decides that returned goods no longer count as revenue. Five products of four squads show that figure.
  Finance publishes an edit of its own at the same time.

  Background:
    Given all seven products are published, and net revenue still includes returned goods

  Scenario: The steward says yes
    When Core leaves returned goods out of net revenue
    And the steward approves every request
    Then all five affected products changed in one release
    And every report shows the same net revenue, lower than before
    And the release before it still shows the old figure
    And the edit Finance made at the same time was not lost
    And an independent audit finds no mistake

  Scenario: The steward says no
    When Core leaves returned goods out of net revenue
    But the steward refuses the first request
    Then every report still shows the old net revenue
    And nobody waits for an answer any more
