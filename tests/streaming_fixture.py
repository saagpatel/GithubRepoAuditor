def stream_response(*, status_code, content, headers):
    import requests

    response = requests.Response()
    response.status_code = status_code
    response._content = content
    response._content_consumed = True
    response.headers.update(headers)
    return response


def prepared_get(get):
    """Attach the actual Requests-prepared URL to a synthetic GET response."""
    import requests

    def request(url, *args, **kwargs):
        params = args[0] if args else kwargs.get("params")
        response = get(url, *args, **kwargs)
        response.request = requests.Request("GET", url, params=params).prepare()
        response.url = response.request.url
        return response

    return request
