"""Create a tiny C# repo whose last commit is "new code" for the agent to test.

    python make_sample.py [folder] [--case NAME] [--with-bug]

Cases: pricing (default), slug, stock, calendar, config. --with-bug plants a
known mistake in the new code so you can check the tests notice it.
"""
import subprocess
import sys
from pathlib import Path

PROPS = ("<TargetFramework>net9.0</TargetFramework><Nullable>enable</Nullable>"
         "<ImplicitUsings>enable</ImplicitUsings>")
LIB = f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>{PROPS}</PropertyGroup>
</Project>
"""
TESTS = f"""<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>{PROPS}</PropertyGroup>
  <ItemGroup>
    <PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.12.0" />
    <PackageReference Include="xunit" Version="2.9.2" />
    <PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" />
    <PackageReference Include="coverlet.collector" Version="6.0.2" />
  </ItemGroup>
  <ItemGroup><ProjectReference Include="../{{ns}}/{{ns}}.csproj" /></ItemGroup>
</Project>
"""

# Each case: namespace, files in the first commit, files in the "new code" commit,
# the existing test, and (file, old text, new text) for the planted mistake.
CASES = {
    "pricing": dict(
        ns="Shop",
        old={"Pricing.cs": """namespace Shop;

public static class Pricing
{
    public static decimal Total(decimal unitPrice, int quantity) => unitPrice * quantity;
}
"""},
        new={"Pricing.cs": """namespace Shop;

public static class Pricing
{
    public static decimal Total(decimal unitPrice, int quantity) => unitPrice * quantity;

    /// <summary>Orders of 100 or more items get 10% off. Negative quantities are rejected.</summary>
    public static decimal BulkTotal(decimal unitPrice, int quantity)
    {
        if (quantity < 0) throw new ArgumentOutOfRangeException(nameof(quantity));
        var total = Total(unitPrice, quantity);
        return quantity >= 100 ? total * 0.9m : total;
    }
}
"""},
        test=("PricingTests.cs", """using Shop;
using Xunit;

public class PricingTests
{
    [Fact]
    public void Total_MultipliesPriceByQuantity() => Assert.Equal(6m, Pricing.Total(2m, 3));
}
"""),
        bug=("Pricing.cs", "quantity >= 100", "quantity > 100"),
    ),
    "slug": dict(
        ns="Slugger",
        old={"Words.cs": """namespace Slugger;

public static class Words
{
    public static int Count(string text) => text.Split(' ', StringSplitOptions.RemoveEmptyEntries).Length;
}
"""},
        new={"Slugs.cs": """using System.Text;

namespace Slugger;

public static class Slugs
{
    /// <summary>
    /// Lowercase letters and digits only; every run of other characters becomes one '-'.
    /// No leading or trailing '-'. Cut to maxLength, then no trailing '-'.
    /// Null throws ArgumentNullException; maxLength below 1 throws ArgumentOutOfRangeException.
    /// </summary>
    public static string Slugify(string? input, int maxLength = 50)
    {
        ArgumentNullException.ThrowIfNull(input);
        if (maxLength < 1) throw new ArgumentOutOfRangeException(nameof(maxLength));
        var builder = new StringBuilder();
        var pendingDash = false;
        foreach (var c in input.ToLowerInvariant())
        {
            if (char.IsAsciiLetterOrDigit(c))
            {
                if (pendingDash && builder.Length > 0) builder.Append('-');
                pendingDash = false;
                builder.Append(c);
            }
            else pendingDash = true;
        }
        var slug = builder.ToString();
        return slug.Length <= maxLength ? slug : slug[..maxLength].TrimEnd('-');
    }
}
"""},
        test=("WordsTests.cs", """using Slugger;
using Xunit;

public class WordsTests
{
    [Fact]
    public void Count_CountsWords() => Assert.Equal(2, Words.Count("a b"));
}
"""),
        bug=("Slugs.cs", "slug[..maxLength].TrimEnd('-')", "slug[..maxLength]"),
        equivalent=[("Slugger/Slugs.cs", 17, "false->true"), ("Slugger/Slugs.cs", 29, "le->lt")],
    ),
    "stock": dict(
        ns="Stock",
        old={"Inventory.cs": """namespace Stock;

public class Inventory
{
    private readonly Dictionary<string, int> _items = new();

    public void Add(string sku, int quantity)
    {
        if (quantity <= 0) throw new ArgumentOutOfRangeException(nameof(quantity));
        _items[sku] = Count(sku) + quantity;
    }

    public int Count(string sku) => _items.TryGetValue(sku, out var n) ? n : 0;
}
"""},
        new={"Inventory.cs": """namespace Stock;

public class Inventory
{
    private readonly Dictionary<string, int> _items = new();

    public void Add(string sku, int quantity)
    {
        if (quantity <= 0) throw new ArgumentOutOfRangeException(nameof(quantity));
        _items[sku] = Count(sku) + quantity;
    }

    public int Count(string sku) => _items.TryGetValue(sku, out var n) ? n : 0;

    /// <summary>Removes items. Throws InvalidOperationException when there is not enough stock.</summary>
    public void Remove(string sku, int quantity)
    {
        if (quantity <= 0) throw new ArgumentOutOfRangeException(nameof(quantity));
        var have = Count(sku);
        if (have < quantity) throw new InvalidOperationException($"Only {have} of {sku} in stock");
        _items[sku] = have - quantity;
    }

    /// <summary>SKUs with fewer than the threshold in stock (including 0), sorted A-Z.</summary>
    public IReadOnlyList<string> LowStock(int threshold) =>
        _items.Where(p => p.Value < threshold).Select(p => p.Key).OrderBy(k => k, StringComparer.Ordinal).ToList();
}
"""},
        test=("InventoryTests.cs", """using Stock;
using Xunit;

public class InventoryTests
{
    [Fact]
    public void Add_IncreasesCount()
    {
        var inventory = new Inventory();
        inventory.Add("A", 5);
        Assert.Equal(5, inventory.Count("A"));
    }
}
"""),
        bug=("Inventory.cs", "have < quantity", "have <= quantity"),
    ),
    "calendar": dict(
        ns="Calendar",
        old={"Days.cs": """namespace Calendar;

public static class Days
{
    public static bool IsWeekend(DateOnly date) => date.DayOfWeek is DayOfWeek.Saturday or DayOfWeek.Sunday;
}
"""},
        new={"BusinessDays.cs": """namespace Calendar;

public static class BusinessDays
{
    /// <summary>
    /// Moves a date by whole working days (Monday to Friday). Negative values go back.
    /// Zero returns the start date unchanged.
    /// </summary>
    public static DateOnly Add(DateOnly start, int days)
    {
        var step = Math.Sign(days);
        var date = start;
        for (var left = Math.Abs(days); left > 0;)
        {
            date = date.AddDays(step);
            if (!Days.IsWeekend(date)) left--;
        }
        return date;
    }
}
"""},
        test=("DaysTests.cs", """using Calendar;
using Xunit;

public class DaysTests
{
    [Fact]
    public void Saturday_IsWeekend() => Assert.True(Days.IsWeekend(new DateOnly(2026, 12, 19)));
}
"""),
        bug=("BusinessDays.cs", "if (!Days.IsWeekend(date)) left--;",
             "if (date.DayOfWeek != DayOfWeek.Sunday) left--;"),
    ),
    "config": dict(
        ns="Config",
        old={"Keys.cs": """namespace Config;

public static class Keys
{
    public static bool IsValid(string key) => key.Length > 0 && key.All(char.IsLetterOrDigit);
}
"""},
        new={"ConfigParser.cs": """namespace Config;

public static class ConfigParser
{
    /// <summary>
    /// Parses key=value lines. Blank lines and lines starting with # are ignored.
    /// Keys and values are trimmed; the value may contain '='. A later duplicate key wins.
    /// A line without '=' or with an empty key throws FormatException naming the 1-based line number.
    /// </summary>
    public static Dictionary<string, string> Parse(string text)
    {
        var result = new Dictionary<string, string>();
        var number = 0;
        foreach (var raw in text.Split('\\n'))
        {
            number++;
            var line = raw.Trim();
            if (line.Length == 0 || line.StartsWith('#')) continue;
            var eq = line.IndexOf('=');
            if (eq < 0) throw new FormatException($"Line {number}: missing '='");
            var key = line[..eq].Trim();
            if (key.Length == 0) throw new FormatException($"Line {number}: empty key");
            result[key] = line[(eq + 1)..].Trim();
        }
        return result;
    }
}
"""},
        test=("KeysTests.cs", """using Config;
using Xunit;

public class KeysTests
{
    [Fact]
    public void Letters_AreValid() => Assert.True(Keys.IsValid("abc"));
}
"""),
        bug=("ConfigParser.cs", "line.IndexOf('=')", "line.LastIndexOf('=')"),
    ),
}


def create(root, case="pricing", with_bug=False):
    """Build the sample repo at root: commit 1 is the old code, commit 2 the new code."""
    root = Path(root)
    spec = CASES[case]
    ns = spec["ns"]
    if root.exists():
        raise SystemExit(f"{root} already exists; delete it or choose another folder")

    def write(name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(*command):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=sample",
                        "-c", "user.email=sample@example.invalid",
                        "-c", "commit.gpgsign=false", *command], check=True, capture_output=True)

    write(".gitignore", "bin/\nobj/\nTestResults/\n")
    write(f"{ns}/{ns}.csproj", LIB)
    for name, text in spec["old"].items():
        write(f"{ns}/{name}", text)
    write(f"{ns}.Tests/{ns}.Tests.csproj", TESTS.replace("{ns}", ns))
    write(f"{ns}.Tests/{spec['test'][0]}", spec["test"][1])
    git("init", "--quiet")
    git("add", "-A")
    git("commit", "--quiet", "-m", "Initial code")
    for name, text in spec["new"].items():
        if with_bug and name == spec["bug"][0]:
            assert spec["bug"][1] in text, (case, spec["bug"])
            text = text.replace(spec["bug"][1], spec["bug"][2])
        write(f"{ns}/{name}", text)
    if spec.get("equivalent"):  # mistakes that change nothing; the scorer must skip them
        write(".mutation-ignore", "\n".join(f"{f}:{n}:{op}" for f, n, op in spec["equivalent"]) + "\n")
    git("add", "-A")
    git("commit", "--quiet", "-m", "Add new code")
    return root.resolve()


def main():
    args = sys.argv[1:]
    case = "pricing"
    if "--case" in args:
        i = args.index("--case")
        case = args[i + 1]
        del args[i:i + 2]
    if case not in CASES:
        raise SystemExit(f"unknown case {case}; choose from {', '.join(CASES)}")
    with_bug = "--with-bug" in args
    args = [a for a in args if a != "--with-bug"]
    print(f"created {create(args[0] if args else 'sample-repo', case, with_bug)}")


if __name__ == "__main__":
    main()
