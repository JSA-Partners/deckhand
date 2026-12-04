from __future__ import annotations

PAGE_SIZE = 250
PAGE = f"(first: {PAGE_SIZE})"
MORE = "pageInfo { hasNextPage }"
CURSOR = "pageInfo { hasNextPage endCursor }"
ISSUE_PAGE = 50
ATTACHMENT_PAGE = 50
DOCUMENT_PAGE = 50
ISSUE_LABEL_PAGE = 20
NESTED_LABEL_PAGE = 10
RELATION_PAGE = 50
NESTED_RELATION_PAGE = 10
TEAM_PROJECT_PAGE = 50
TEAM_LABEL_PAGE = 100
PROJECT_LABEL_LIMIT = 10
PROJECT_LABEL_PAGE = f"(first: {PROJECT_LABEL_LIMIT})"
PROJECT_LABELS_FIELD = f"labels{PROJECT_LABEL_PAGE} {{ nodes {{ name }} {MORE} }}"
PROJECT_FIELDS = (
    f"id name description startDate targetDate sortOrder lead {{ id name }} {PROJECT_LABELS_FIELD} "
    "anyIssue: issues(first: 1) { nodes { id } } "
    "unfinished: issues(first: 1, filter: { state: { name: { nin: $finished } } }) { nodes { id } }"
)

TEAM_ID = """
query TeamId($key: String!) {
  teams(first: 1, filter: { key: { eq: $key } }) { nodes { id } }
}
"""

LABEL_IDS = """
query LabelIds($names: [String!]!, $teamId: ID!) {
  issueLabels(filter: { name: { in: $names }, or: [{ team: { id: { eq: $teamId } } }, { team: { null: true } }] }) {
    nodes { id name }
  }
}
"""

ATTACHMENT_FIELDS = "id url creator { id } createdAt metadata"
ATTACHMENTS = (
    f"attachments(first: {ATTACHMENT_PAGE}, includeArchived: true) {{ nodes {{ {ATTACHMENT_FIELDS} }} {CURSOR} }}"
)

ISSUE_FIELDS = (
    "id identifier number branchName title description url archivedAt team { key } project { id } "
    "assignee { id name } "
    f"labels(first: {ISSUE_LABEL_PAGE}) {{ nodes {{ id name }} {CURSOR} }}"
)
RELATIONS = f"relations(first: {RELATION_PAGE}) {{ nodes {{ type relatedIssue {{ id }} }} {CURSOR} }}"
INVERSE_RELATIONS = f"inverseRelations(first: {RELATION_PAGE}) {{ nodes {{ type issue {{ id }} }} {CURSOR} }}"
# Linear refuses a query past its complexity limit, and nested pages multiply by the issue page.
NESTED_RELATIONS = f"relations(first: {NESTED_RELATION_PAGE}) {{ nodes {{ type relatedIssue {{ id }} }} {CURSOR} }}"
NESTED_INVERSE_RELATIONS = (
    f"inverseRelations(first: {NESTED_RELATION_PAGE}) {{ nodes {{ type issue {{ id }} }} {CURSOR} }}"
)

ISSUE = f"""
query Issue($id: String!) {{
  issue(id: $id) {{ {ISSUE_FIELDS} }}
}}
"""

ISSUES = f"""
query Issues($ids: [ID!]!) {{
  issues(first: {ISSUE_PAGE}, includeArchived: true, filter: {{ id: {{ in: $ids }} }}) {{
    nodes {{ {ISSUE_FIELDS} {ATTACHMENTS} state {{ name type }} completedAt }}
  }}
}}
"""

ISSUE_LABELS = f"""
query IssueLabels($id: String!, $after: String) {{
  issue(id: $id) {{ labels(first: {ISSUE_LABEL_PAGE}, after: $after) {{ nodes {{ id name }} {CURSOR} }} }}
}}
"""

ISSUE_ATTACHMENTS = f"""
query IssueAttachments($id: String!, $after: String) {{
  issue(id: $id) {{
    attachments(first: {ATTACHMENT_PAGE}, after: $after, includeArchived: true) {{
      nodes {{ {ATTACHMENT_FIELDS} }} {CURSOR}
    }}
  }}
}}
"""

TEAM_PROJECTS = f"""
query TeamProjects($id: String!, $after: String, $finished: [String!]!, $settings: ID!) {{
  team(id: $id) {{
    settings: issues(filter: {{ id: {{ eq: $settings }} }}, includeArchived: true) {{
      nodes {{ id {ATTACHMENTS} }}
    }}
    projects(first: {TEAM_PROJECT_PAGE}, after: $after) {{
      nodes {{ {PROJECT_FIELDS} }}
      {CURSOR}
    }}
  }}
}}
"""

# Only started features that are unfinished or named come back, so a read costs the same on any team history.
FEATURE_PROJECTS = f"""
query FeatureProjects(
  $id: String!, $after: String, $finished: [String!]!, $settings: ID!, $label: String!, $also: [ID!]!
) {{
  team(id: $id) {{
    settings: issues(filter: {{ id: {{ eq: $settings }} }}, includeArchived: true) {{
      nodes {{ id {ATTACHMENTS} }}
    }}
    projects(
      first: {TEAM_PROJECT_PAGE}
      after: $after
      filter: {{
        labels: {{ some: {{ name: {{ eq: $label }} }} }}
        startDate: {{ null: false }}
        or: [
          {{ issues: {{ some: {{ state: {{ name: {{ nin: $finished }} }} }} }} }}
          {{ issues: {{ length: {{ eq: 0 }} }} }}
          {{ id: {{ in: $also }} }}
        ]
      }}
    ) {{
      nodes {{ {PROJECT_FIELDS} }}
      {CURSOR}
    }}
  }}
}}
"""

PROJECT = f"""
query Project($id: String!, $finished: [String!]!) {{
  project(id: $id) {{ {PROJECT_FIELDS} }}
}}
"""


def last_merges(count: int) -> str:
    variables = ", ".join(f"$p{n}: String!" for n in range(count))
    fields = " ".join(
        f"p{n}: project(id: $p{n}) {{ issues(first: {ISSUE_PAGE}, filter: {{ completedAt: {{ null: false }} }}) "
        f"{{ nodes {{ completedAt }} {MORE} }} }}"
        for n in range(count)
    )
    return f"query LastMerges({variables}) {{ {fields} }}"


PROJECT_LABEL_IDS = """
query ProjectLabelIds($names: [String!]!) {
  projectLabels(filter: { name: { in: $names } }) { nodes { id name } }
}
"""

WORKSPACE_PROJECT_LABELS = f"""
query WorkspaceProjectLabels {{
  projectLabels(first: {PAGE_SIZE}, filter: {{ team: {{ null: true }} }}) {{ nodes {{ id name isGroup }} {MORE} }}
}}
"""

PROJECT_LABEL_CREATE = """
mutation ProjectLabelCreate($input: ProjectLabelCreateInput!) {
  projectLabelCreate(input: $input) { success }
}
"""

PROJECT_ISSUES = f"""
query ProjectIssues($id: String!, $after: String) {{
  project(id: $id) {{
    issues(first: {ISSUE_PAGE}, after: $after, includeArchived: true) {{
      nodes {{
        id
        identifier
        number
        branchName
        title
        description
        url
        archivedAt
        team {{ key }}
        state {{ name type }}
        completedAt
        assignee {{ id name }}
        labels(first: {NESTED_LABEL_PAGE}) {{ nodes {{ id name }} {CURSOR} }}
        {NESTED_RELATIONS}
        {NESTED_INVERSE_RELATIONS}
        {ATTACHMENTS}
      }}
      {CURSOR}
    }}
  }}
}}
"""

PROJECT_CREATE = """
mutation ProjectCreate($input: ProjectCreateInput!) {
  projectCreate(input: $input) { success project { id } }
}
"""

PROJECT_UPDATE = """
mutation ProjectUpdate($id: String!, $input: ProjectUpdateInput!) {
  projectUpdate(id: $id, input: $input) { success }
}
"""

PROJECT_DELETE = """
mutation ProjectDelete($id: String!) {
  projectDelete(id: $id) { success }
}
"""

PROJECT_DOCUMENTS = f"""
query ProjectDocuments($id: String!, $after: String) {{
  project(id: $id) {{
    documents(first: {DOCUMENT_PAGE}, after: $after) {{ nodes {{ id title url content updatedAt }} {CURSOR} }}
  }}
}}
"""

VIEWER = """
query Viewer {
  viewer { id name }
}
"""

ISSUE_RELATIONS = f"""
query IssueRelations($id: String!) {{
  issue(id: $id) {{ id {RELATIONS} {INVERSE_RELATIONS} }}
}}
"""

ISSUE_RELATIONS_PAGE = f"""
query IssueRelationsPage($id: String!, $after: String) {{
  issue(id: $id) {{
    relations(first: {RELATION_PAGE}, after: $after) {{ nodes {{ type relatedIssue {{ id }} }} {CURSOR} }}
  }}
}}
"""

ISSUE_INVERSE_RELATIONS_PAGE = f"""
query IssueInverseRelationsPage($id: String!, $after: String) {{
  issue(id: $id) {{
    inverseRelations(first: {RELATION_PAGE}, after: $after) {{ nodes {{ type issue {{ id }} }} {CURSOR} }}
  }}
}}
"""

ISSUE_CREATE = """
mutation IssueCreate($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { id } }
}
"""

ISSUE_UPDATE = """
mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) { success issue { assignee { id } } }
}
"""

DOCUMENT = """
query Document($id: String!) {
  document(id: $id) { id title content issue { id } project { id } }
}
"""

DOCUMENT_CREATE = """
mutation DocumentCreate($input: DocumentCreateInput!) {
  documentCreate(input: $input) { success document { id } }
}
"""

DOCUMENT_UPDATE = """
mutation DocumentUpdate($id: String!, $input: DocumentUpdateInput!) {
  documentUpdate(id: $id, input: $input) { success }
}
"""

ATTACHMENT_CREATE = """
mutation AttachmentCreate($input: AttachmentCreateInput!) {
  attachmentCreate(input: $input) {
    success
    attachment { id url creator { id } createdAt metadata }
  }
}
"""

LEGACY_ATTACHMENTS = f"""
query LegacyAttachments($after: String) {{
  attachments(first: {PAGE_SIZE}, after: $after, filter: {{ url: {{ startsWith: "https://deckhand.invalid/" }} }}) {{
    nodes {{ id url issue {{ team {{ id }} }} }} {CURSOR}
  }}
}}
"""

ATTACHMENT_DELETE = """
mutation AttachmentDelete($id: String!) {
  attachmentDelete(id: $id) { success }
}
"""

RELATION_CREATE = """
mutation IssueRelationCreate($input: IssueRelationCreateInput!) {
  issueRelationCreate(input: $input) { success }
}
"""

TEAM_BY_KEY = """
query TeamByKey($key: String!) {
  teams(filter: { key: { eq: $key } }) {
    nodes { id key autoArchivePeriod autoCloseParentIssues }
  }
}
"""

TEAM_STATES = f"""
query TeamStates($id: String!) {{
  team(id: $id) {{
    states{PAGE} {{ nodes {{ id name type }} {MORE} }}
  }}
}}
"""

TEAM_LABELS = f"""
query TeamLabels($id: String!, $after: String) {{
  team(id: $id) {{
    labels(first: {TEAM_LABEL_PAGE}, after: $after) {{ nodes {{ id name isGroup parent {{ name }} }} {CURSOR} }}
  }}
}}
"""

TEAM_AUTOMATION = f"""
query TeamAutomation($id: String!) {{
  team(id: $id) {{
    gitAutomationStates{PAGE} {{ nodes {{ id event state {{ name }} }} {MORE} }}
  }}
}}
"""

WORKFLOW_STATE_CREATE = """
mutation WorkflowStateCreate($input: WorkflowStateCreateInput!) {
  workflowStateCreate(input: $input) { success }
}
"""

GIT_AUTOMATION_STATE_CREATE = """
mutation GitAutomationStateCreate($input: GitAutomationStateCreateInput!) {
  gitAutomationStateCreate(input: $input) { success }
}
"""

GIT_AUTOMATION_STATE_UPDATE = """
mutation GitAutomationStateUpdate($id: String!, $input: GitAutomationStateUpdateInput!) {
  gitAutomationStateUpdate(id: $id, input: $input) { success }
}
"""

ISSUE_LABEL_CREATE = """
mutation IssueLabelCreate($input: IssueLabelCreateInput!) {
  issueLabelCreate(input: $input) { success }
}
"""

TEAM_UPDATE = """
mutation TeamUpdate($id: String!, $input: TeamUpdateInput!) {
  teamUpdate(id: $id, input: $input) { success }
}
"""
