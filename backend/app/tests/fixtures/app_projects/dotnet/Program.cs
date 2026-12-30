using Humanizer;

var app = WebApplication.CreateBuilder(args).Build();
app.MapGet("/", () => new { text = "hello from dotnet", number = 3.ToWords() });
app.Run();
