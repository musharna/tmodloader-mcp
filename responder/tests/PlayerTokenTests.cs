using TModLoaderMcp.DevBridge;
using Xunit;

namespace Responder.Tests
{
	/// <summary>
	/// The same table as tests/test_player_token.py, deliberately duplicated.
	///
	/// The mod and the harness each compute this token from a name only they
	/// hold — Main.LocalPlayer.name here, Session.player there — and then have
	/// to open the same file. Nothing at runtime would notice them disagreeing:
	/// each would write and read its own name happily, and the harness would
	/// simply wait forever for an answer the mod had already written somewhere
	/// else. This table is the only place that disagreement is visible.
	/// </summary>
	public class PlayerTokenTests
	{
		[Theory]
		[InlineData("n43n", "n43n-003f")]
		[InlineData("Big Bird", "big-bird-44a3")]
		[InlineData("BigBird", "bigbird-ca4c")]
		public void TheTokenForANameIsExactlyThis(string name, string expected) {
			Assert.Equal(expected, DevArtifacts.PlayerToken(name));
		}

		[Fact]
		public void TwoNamesThatSlugAlikeStillDiffer() {
			var a = DevArtifacts.PlayerToken("Big Bird");
			var b = DevArtifacts.PlayerToken("BigBird");
			// Positive control in the same test: this cannot pass by both
			// being null.
			Assert.False(string.IsNullOrEmpty(a));
			Assert.False(string.IsNullOrEmpty(b));
			Assert.NotEqual(a, b);
		}

		[Fact]
		public void ANameWithNoAlphanumericsStillProducesAUsableToken() {
			var token = DevArtifacts.PlayerToken("!!!");
			Assert.False(string.IsNullOrEmpty(token));
			Assert.False(token.StartsWith("-"));
		}

		/// <summary>
		/// A name holding an UNPAIRED surrogate, which a .NET string (and a
		/// Python one) can carry and UTF-8 cannot. Encoding.UTF8 writes each
		/// one as U+FFFD (EF BF BD) rather than throwing, and those are the
		/// bytes the harness has to hash too - so the expected tokens here are
		/// the harness's, and this test is what says the two agree. A Fact,
		/// not InlineData: xUnit serialises theory data, and a lone surrogate
		/// is not something to trust a serialiser with.
		/// </summary>
		[Fact]
		public void ALoneSurrogateHashesAsTheReplacementCharacter() {
			Assert.Equal("bob-2e27", DevArtifacts.PlayerToken("Bob\ud800"));
			// The exact input issue 126 crashed on. A lone high and a lone
			// low surrogate both become U+FFFD, so they share a token.
			Assert.Equal("player-9b75", DevArtifacts.PlayerToken("\ud800"));
			Assert.Equal("player-9b75", DevArtifacts.PlayerToken("\udfff"));
			// The same bytes as a literal U+FFFD, which is what makes it the
			// replacement character and not some other encoding of it.
			Assert.Equal("bob-2e27", DevArtifacts.PlayerToken("Bob\ufffd"));
			// Positive control: a PAIRED surrogate is a real character and
			// hashes as its four UTF-8 bytes, not as two replacements.
			Assert.Equal("bob-1a4d", DevArtifacts.PlayerToken("Bob\ud83d\ude00"));
		}

		/// <summary>
		/// Where .NET's string rules and Python's differ, this side's are the
		/// ones that name the files, so the harness has to follow them. The same
		/// table is tests/test_player_token.py DOTNET_RULE_VECTORS. U+001C-U+001F
		/// are not char.IsWhiteSpace (Python's isspace says they are), and the
		/// invariant culture leaves U+0130 uppercase where Python's lower()
		/// writes an ASCII 'i' plus a combining dot.
		/// </summary>
		[Fact]
		public void DotNetsWhitespaceAndCasingDecideTheToken() {
			Assert.Equal("player-ad1e", DevArtifacts.PlayerToken("\u001f"));
			Assert.Equal("player-0398", DevArtifacts.PlayerToken("\u001c"));
			Assert.Equal("player-5939", DevArtifacts.PlayerToken(" \u001e "));
			Assert.Equal("bob-533f", DevArtifacts.PlayerToken("bob\u001f"));
			Assert.Equal("lker-34de", DevArtifacts.PlayerToken("\u0130lker"));
			Assert.Equal("x-y-7c18", DevArtifacts.PlayerToken("x\u0130y"));
			// Positive controls: the Kelvin sign lowers to ASCII k on both
			// sides, and real whitespace is still no character.
			Assert.Equal("kelvin-104e", DevArtifacts.PlayerToken("\u212aelvin"));
			Assert.Null(DevArtifacts.PlayerToken("\t\u3000\u00a0\n"));
		}

		[Theory]
		[InlineData(null)]
		[InlineData("")]
		[InlineData("   ")]
		public void NoCharacterYetHasNoToken(string empty) {
			Assert.Null(DevArtifacts.PlayerToken(empty));
		}
	}
}
