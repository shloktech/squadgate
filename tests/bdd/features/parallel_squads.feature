Feature: Squads work in parallel
  Four squads build on each other's products at the same time. Nobody waits for a release date,
  and nobody can read something half finished.

  Scenario: Four squads build seven products at the same time
    Given a new warehouse that holds nothing but raw data
    When core, finance, growth and supply build their products at the same time
    Then all seven products can be read
    And wrong drafts were stopped on the way
    And the two readers who kept asking never saw a mixed state
    And every report shows the same net revenue
    And an independent audit finds no mistake
