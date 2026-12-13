// 沙盒試跑用的最小 EditMode 測試：複製到 Assets/Tests/Editor/，跟 SandboxSmokeTests.asmdef 放一起。
using NUnit.Framework;

public class SandboxSmokeTest
{
    [Test]
    public void SandboxRuns()
    {
        Assert.AreEqual(2, 1 + 1);
    }
}
