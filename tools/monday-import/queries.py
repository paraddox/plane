"""Read-only operations for monday.com's 2026-10 GraphQL schema."""

API_VERSION = "2026-10"

ACCOUNT = """
query Account {
  version { value }
  account { id name slug }
}
"""

QUOTA = """
query DailyQuota {
  version { value }
  account { id }
  platform_api { daily_limit { total consumption } }
}
"""

INVENTORY = """
query Inventory($state: State!, $page: Int!, $workspaces: [ID]) {
  boards(state: $state, page: $page, workspace_ids: $workspaces,
         hierarchy_types: [classic, multi_level]) {
    id name url state type board_kind workspace_id workspace { name } hierarchy_type items_count updated_at
  }
}
"""

# Board.access_level describes only the caller, not the other account users.
ACCESS_USERS = """
query AccessUsers($page: Int!) {
  users(page: $page, status: [ACTIVE], user_kind: {in: [BASIC]}) {
    id name email kind status is_deleted is_email_confirmed
    teams { id }
  }
}
"""

ACCESS_BOARD = """
query AccessBoard($id: ID!, $page: Int!) {
  boards(ids: [$id], hierarchy_types: [classic, multi_level]) {
    id board_kind workspace_id permissions
    owners { id }
    subscribers { id }
    team_owners(page: $page) { id }
    team_subscribers(page: $page) { id }
  }
}
"""

ACCESS_WORKSPACE = """
query AccessWorkspace($id: ID!, $page: Int!) {
  workspaces(ids: [$id]) {
    id kind
    users_subscribers(page: $page) { id }
    owners_subscribers(page: $page) { id }
    teams_subscribers(page: $page) { id }
    team_owners_subscribers(page: $page) { id }
  }
}
"""

BOARD = """
query Board($id: ID!) {
  boards(ids: [$id], hierarchy_types: [classic, multi_level]) {
    id name url state type board_kind workspace_id workspace { name } hierarchy_type items_count updated_at description
    groups { id title position color }
    columns { id title type settings }
  }
}
"""

# Enumerate IDs first to finish the cursor before fetching histories and files.
FIRST = """
query First($id: ID!) {
  boards(ids: [$id], hierarchy_types: [classic, multi_level]) {
    id
    items_page(limit: 500) { cursor items { id subitems { id } } }
  }
}
"""

NEXT = """
query Next($cursor: String!) {
  next_items_page(cursor: $cursor, limit: 500) { cursor items { id subitems { id } } }
}
"""

ASSET = """
fragment File on Asset { id name file_size file_extension created_at }
"""

UPDATE = (
    ASSET
    + """
fragment Post on Update {
  id item_id creator_id created_at updated_at body text_body
  assets { ...File }
  replies { id creator_id created_at updated_at body text_body assets { ...File } }
}
"""
)

BLOCK = """
fragment Block on DocumentBlock { id type position parent_block_id content }
"""

ITEMS = (
    UPDATE
    + BLOCK
    + """
query Items($ids: [ID!]!) {
  items(ids: $ids, exclude_nonactive: true) {
    id name url state created_at updated_at creator_id board { id }
    group { id } parent_item { id }
    assets(assets_source: all) { ...File }
    description { blocks { ...Block } }
    updates_page { cursor updates { ...Post } }
    column_values(capabilities: [CALCULATED]) {
      id type text value column { title }
      ... on PeopleValue { persons_and_teams { id kind } }
      ... on StatusValue { label is_done updated_at }
      ... on BatteryValue { battery_value { count key } }
      ... on LinkValue { url url_text }
      ... on DateValue { date time }
      ... on TimelineValue { from to }
      ... on TagsValue { tags { id name color } }
      ... on BoardRelationValue { display_value linked_item_ids }
      ... on DependencyValue { display_value linked_item_ids dependency_links { linked_item_id dependency_type lag } }
      ... on MirrorValue { display_value }
      ... on FileValue {
        files {
          __typename
          ... on FileAssetValue { asset { ...File } }
          ... on FileAssetInvalidValue { asset_id invalid_name: name error }
          ... on FileLinkValue { name url }
          ... on FileDocValue { object_id url }
        }
      }
    }
  }
}
"""
)

UPDATES = (
    UPDATE
    + """
query Updates($id: ID!, $cursor: String!) {
  items(ids: [$id]) { updates_page(cursor: $cursor) { cursor updates { ...Post } } }
}
"""
)

BOARD_UPDATES = (
    UPDATE
    + """
query BoardUpdates($id: ID!, $page: Int!) {
  boards(ids: [$id], hierarchy_types: [classic, multi_level]) {
    updates(board_updates_only: true, page: $page) { ...Post }
  }
}
"""
)

BLOCKS = (
    BLOCK
    + """
query Description($id: ID!, $page: Int!) {
  items(ids: [$id]) { description { blocks(page: $page) { ...Block } } }
}
"""
)

FORMULAS = """
query Formulas($ids: [ID!]!, $columns: [String!]!) {
  items(ids: $ids) {
    id column_values(ids: $columns, types: [formula]) {
      id ... on FormulaValue { display_value }
    }
  }
}
"""

USERS = """
query Users($ids: [ID!]!) {
  users(ids: $ids) { id name email }
}
"""

INACTIVE_USERS = """
query InactiveUsers($ids: [ID!]!) {
  users(ids: $ids, status: [INACTIVE]) { id name }
}
"""

ASSETS = (
    ASSET
    + """
query ReferencedAssets($ids: [ID!]!) {
  assets(ids: $ids) { ...File }
}
"""
)

DOWNLOAD = """
query Download($ids: [ID!]!) {
  assets(ids: $ids) { id public_url }
}
"""
