FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY rules.csproj .
RUN dotnet restore -r linux-x64
COPY *.cs ./
RUN dotnet publish -c Release --no-restore -r linux-x64 --no-self-contained -o /out

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /out .
USER app
ENV ASPNETCORE_URLS=http://+:8080
ENTRYPOINT ["dotnet", "tsg-rules.dll"]
