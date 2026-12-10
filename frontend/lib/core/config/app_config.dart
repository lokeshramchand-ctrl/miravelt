/// Runtime config, supplied via --dart-define (see frontend/README.md).
///
/// The API base URL itself is NOT here - see api_environment.dart's
/// [ApiEnvironment], which is the single source of truth for both backend
/// targets (deployed vs. localhost) and is switchable at runtime.
///
/// MIRAVELT_API_KEY has no client-facing issuance endpoint (see
/// docs/API_REFERENCE.md §0) - it's a static value the app ships/configures
/// with, the same way the backend operator holds it.
abstract final class AppConfig {
  static const String apiKey = String.fromEnvironment('MIRAVELT_API_KEY', defaultValue: placeholderApiKey);

  /// What [apiKey] falls back to when no key was passed at build time -
  /// surfaced in Developer settings so a keyless release build is obvious.
  static const String placeholderApiKey = 'miravelt_test_key_123'; // gitleaks:allow - public test placeholder, not a credential

  /// Pre-fills the login form in debug builds so sign-in during development
  /// is one tap. Passed at run time, never committed:
  /// flutter run --dart-define=DEV_EMAIL=... --dart-define=DEV_PASSWORD=...
  static const String devEmail = String.fromEnvironment('DEV_EMAIL');
  static const String devPassword = String.fromEnvironment('DEV_PASSWORD');
}
