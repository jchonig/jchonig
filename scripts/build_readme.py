
import datetime
import jinja2
import os
import pathlib
import pprint
import re
import sys
import time

import requests

REPO_QUERY="""
query {
  viewer {
    repositories(first: 100, privacy: PUBLIC, ownerAffiliations: OWNER,
                 after: %s) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        name
        nameWithOwner
        description
        isArchived
        isFork
        parent {
          nameWithOwner
          url
        }
        stargazers {
          totalCount
        }
        url
        releases(first: 1, orderBy: {field: CREATED_AT, direction: DESC}) {
          nodes {
            name
            tagName
            isDraft
            publishedAt
            url
          }
        }
      }
    }
  }
}
"""

# How many releases to list in the Recent releases section
RECENT_RELEASES = 8

# GitHub's GraphQL API intermittently returns these when a query is
# briefly overloaded or times out server-side.  They're transient, so
# we retry with exponential backoff.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_RETRIES = 5

ORG_QUERY="""
query {
  viewer {
    organizations(first: 100, after:%s) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        avatarUrl(size: 40)
        login
        name
        description
        url
      }
    }
  }
}
"""

def repo_parser(result, data):
    """ Parse the repo data """

    repos = {}

    for repo in data:
        if repo["isArchived"] or repo["nameWithOwner"].startswith("FRC5254"):
            continue
        repos[repo["nameWithOwner"]] = repo

    result.setdefault("repos", {})
    result["repos"].update(repos)

URL_RE = re.compile(r"(?<![<(])(https?://[^\s<>()|]+)")

def cell(value):
    """ Make a value safe for a Markdown table cell """

    text = " ".join(str(value or "").split())
    if not text:
        return "\u2014"
    text = text.replace("|", "\\|")
    return URL_RE.sub(r"<\1>", text)

def make_query(query, after_cursor=None):
    """ Insert the cursor into the query """

    return query % (after_cursor or "null")

def org_parser(result, data):
    """ Parse the requested data """

    orgs = {}

    for org in data:
        orgs[org["login"]] = org

    result.setdefault("orgs", {})
    result["orgs"].update(orgs)

def release_name(repo_name, release):
    """ Release name without a leading repo name, falling back to the tag """

    name = (release["name"] or "").strip()
    if name.lower().startswith(repo_name.lower()):
        name = name[len(repo_name):].strip()
    return name or release["tagName"]

def recent_releases(repos, count=RECENT_RELEASES):
    """ Return the latest published release of each repo, newest first """

    releases = []
    for repo in repos.values():
        for release in repo["releases"]["nodes"]:
            if release["isDraft"] or not release["publishedAt"]:
                continue
            releases.append({
                "repo": repo["name"],
                "repo_url": repo["url"],
                "name": release_name(repo["name"], release),
                "url": release["url"],
                "published_at": release["publishedAt"],
                "published_day": release["publishedAt"].split("T")[0],
            })

    releases.sort(key=lambda release: release["published_at"], reverse=True)
    return releases[:count]

def execute_query(oauth_token, query):
    """ Run a GraphQL query, retrying transient errors with backoff """

    for attempt in range(MAX_RETRIES):
        last_attempt = attempt == MAX_RETRIES - 1
        try:
            response = requests.post(
                "https://api.github.com/graphql",
                json={"query": query},
                headers={"Authorization": "Bearer {}".format(oauth_token)},
                timeout=60,
            )
            response.raise_for_status()
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code
            if status not in RETRYABLE_STATUS or last_attempt:
                raise
            print("GraphQL HTTP %s error, retrying..." % status)
        except requests.exceptions.RequestException as error:
            if last_attempt:
                raise
            print("GraphQL network error (%s), retrying..." % error)
        else:
            data = response.json()
            # GraphQL reports query errors with HTTP 200
            if data.get("errors"):
                raise RuntimeError("GraphQL errors: %s" % data["errors"])
            return data
        time.sleep(2 ** attempt)

def fetch_ql(oauth_token, query, category, parser):
    """ Execute a query and return the data """
    has_next_page = True
    after_cursor = None

    result = {}

    while has_next_page:
        data = execute_query(oauth_token, make_query(query, after_cursor))

        viewer = data["data"]["viewer"]
        parser(result, viewer[category]["nodes"])
        has_next_page = viewer[category]["pageInfo"][
            "hasNextPage"
        ]
        after_cursor = viewer[category]["pageInfo"]["endCursor"]

    return result

def main():
    """ Where it all happens """

    root = pathlib.Path(__file__).parent.parent.resolve()
    print("root: %s" % root)

    token = os.environ.get("JCHONIG_TOKEN", "")

    # Set up our environment to find the template
    j2_env = jinja2.Environment(loader=jinja2.FileSystemLoader(
        os.path.join(root, "templates"),
        followlinks=True),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True)
    j2_env.filters["cell"] = cell
    template = "README.md.j2"

    params = {
        'created': {
            'template': "README.md.j2",
            'at': datetime.datetime.now(datetime.timezone.utc).isoformat()
        }
    }

    params.update(fetch_ql(token, ORG_QUERY, "organizations", org_parser))
    params.update(fetch_ql(token, REPO_QUERY, "repositories", repo_parser))
    params["releases"] = recent_releases(params.get("repos", {}))

    pprint.pprint(params)

    try:
        contents = j2_env.get_template(template).render(**params)
    except jinja2.exceptions.TemplateNotFound as error:
        print("Template not found: %s" % error)
        return
    except (TypeError, jinja2.exceptions.TemplateError) as error:
        print("Templating error: %s" % error)
        return

    with open(os.path.join(root, "README.md"), "w") as filep:
        filep.write(contents)

if __name__ == "__main__":
    main()
    sys.exit(0)
