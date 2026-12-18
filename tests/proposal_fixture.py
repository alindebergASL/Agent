"""Submit the application's actual proposal forms in worker journeys."""

from html.parser import HTMLParser


class ProposalForms(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.forms = {}
        self.action = ""
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.action = attrs.get("action", "")
        if tag == "input" and attrs.get("name") == "token" and "/proposals/" in self.action:
            self.forms[self.action] = attrs["value"]

    def handle_endtag(self, tag):
        if tag == "form":
            self.action = ""

    def single(self, action="save"):
        form, = [(url, {"token": token}) for url, token in self.forms.items() if url.endswith("/" + action)]
        return form


def save_proposal(client, path):
    url, data = ProposalForms(client.get(path).text).single()
    result = client.post(url, data=data, follow_redirects=False)
    assert result.status_code == 303, result.text
