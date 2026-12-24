using Newtonsoft.Json;

namespace Tsg.Rules;

public class Program
{
    public static void Main(string[] args)
    {
        if (args is ["check-full-combos", var file])
        {
            Checks.FullCombos(file);
            return;
        }

        if (args is ["check-packets", var directory, var maps])
        {
            Checks.Packets(directory, int.Parse(maps));
            return;
        }

        if (args is ["make-play", var osu, var ruleset, var mods, var badness, var output])
        {
            Checks.MakePlay(osu, int.Parse(ruleset), mods, double.Parse(badness), output);
            return;
        }

        if (args is ["check-captures", var captures])
        {
            Checks.Captures(captures);
            return;
        }

        var builder = WebApplication.CreateSlimBuilder(args);
        // a long marathon is a few MB of frames
        builder.WebHost.ConfigureKestrel(o => o.Limits.MaxRequestBodySize = 64 * 1024 * 1024);
        var app = builder.Build();

        app.MapGet("/health", () => "ok");
        app.MapPost("/replay", async (HttpRequest http) =>
        {
            using var reader = new StreamReader(http.Body);
            string body = await reader.ReadToEndAsync();

            try
            {
                var request = JsonConvert.DeserializeObject<ConversionRequest>(body)!;
                return Results.Content(JsonConvert.SerializeObject(Conversion.Convert(request)), "application/json");
            }
            catch (Exception e)
            {
                app.Logger.LogError(e, "conversion failed");
                return Results.StatusCode(StatusCodes.Status422UnprocessableEntity);
            }
        });

        app.MapPost("/file", async (HttpRequest http) =>
        {
            using var reader = new StreamReader(http.Body);
            string body = await reader.ReadToEndAsync();

            try
            {
                var file = JsonConvert.DeserializeObject<FileRequest>(body)!;
                return Results.Content(JsonConvert.SerializeObject(Conversion.Convert(ReplayFile.Read(file))), "application/json");
            }
            catch (Exception e)
            {
                app.Logger.LogError(e, "replay file not read");
                return Results.StatusCode(StatusCodes.Status422UnprocessableEntity);
            }
        });

        app.Run();
    }
}
