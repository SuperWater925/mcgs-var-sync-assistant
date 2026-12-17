using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Text;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;

namespace PlcMcgsSync.SelfTest;

// An independent wire fixture. No sockets, Python process or real project files.
internal sealed class ContractTransport(string authority = "https://fixture.invalid") : HttpMessageHandler
{
    public HttpClient CreateClient() => new(this) { BaseAddress = new Uri(authority) };
    private sealed record Exchange(string Route, string Response, string? Body, HttpStatusCode Code);
    private readonly Queue<Exchange> _expected = new();
    public int Count { get; private set; }

    public void Expect(string route, string response, string? body = null, HttpStatusCode code = HttpStatusCode.OK)
    {
        _expected.Enqueue(new(route, response, body, code));
    }

    public void AssertComplete()
    {
        if (_expected.TryPeek(out var next)) throw new Exception("未发出预期请求 " + next.Route);
    }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
    {
        if (!_expected.TryDequeue(out var expected)) throw new Exception("意外请求 " + request.RequestUri);
        var uri = request.RequestUri!;
        var route = $"{request.Method} {uri.PathAndQuery}";
        if (uri.GetLeftPart(UriPartial.Authority) != authority || route != expected.Route)
            throw new Exception($"请求地址不匹配，预期 {expected.Route}，收到 {request.Method} {uri}");
        if (expected.Body is null)
        {
            if (request.Content is not null) throw new Exception(route + " 不应包含请求体");
        }
        else
        {
            var body = request.Content ?? throw new Exception(route + " 缺少 JSON 请求体");
            var media = body.Headers.ContentType;
            if (media?.MediaType == "text/csv")
            {
                var data = await body.ReadAsByteArrayAsync(ct);
                if (expected.Body != Convert.ToBase64String(data)) throw new Exception(route + " 名称表字节不一致");
            }
            else
            {
            if (media?.MediaType != "application/json" || media.CharSet != "utf-8" || body.Headers.ContentLength is null)
                throw new Exception(route + " 请求头应包含 UTF-8 JSON 类型及长度");
            var actual = await body.ReadAsStringAsync(ct);
            if (!JsonNode.DeepEquals(JsonNode.Parse(expected.Body), JsonNode.Parse(actual)))
                throw new Exception($"{route} 请求体不一致\n预期 {expected.Body}\n实际 {actual}");
            }
        }
        Count++;
        return new HttpResponseMessage(expected.Code)
        {
            Content = new StringContent(expected.Response, Encoding.UTF8, "application/json")
        };
    }
}
