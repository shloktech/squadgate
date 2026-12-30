Feature: People only ever read correct numbers
  A draft can look right and still be wrong. It is compared with a second calculation from raw data,
  row by row, before anybody can read it.

  Background:
    Given all seven products are published in their first version

  Scenario Outline: A draft with a typical mistake is refused
    When <squad> submits a draft of <product> with the mistake "<mistake>"
    Then it is refused, and "<check>" is the reason given for <product>
    And readers still see the release from before

    Examples:
      | squad   | product          | mistake                                      | check                |
      | core    | order_lines      | join misses part of the key                  | grain                |
      | core    | order_lines      | duplicates hidden instead of fixing the join | value:supply_cost    |
      | finance | revenue_monthly  | wrong date column                            | missing_rows         |
      | growth  | customer_value   | inner join drops rows without a match        | missing_rows         |
      | growth  | customer_value   | missing values left as NULL                  | not_null:net_revenue |
      | growth  | nation_scorecard | inner join drops rows without a match        | value:customers      |
      | supply  | supplier_margin  | gross amount used as net                     | value:net_revenue    |

  Scenario: The right total in the wrong months
    When finance submits a draft of revenue_monthly with the mistake "wrong date column"
    Then its grand total is the same as the live one
    But it is refused
    And readers still see the release from before
