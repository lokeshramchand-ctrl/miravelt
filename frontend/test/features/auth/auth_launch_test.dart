import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage_platform_interface/flutter_secure_storage_platform_interface.dart';
import 'package:flutter_test/flutter_test.dart';

import 'package:miravelt/core/network/api_client.dart';
import 'package:miravelt/core/network/api_exception.dart';
import 'package:miravelt/core/network/auth_interceptor.dart';
import 'package:miravelt/core/providers/core_providers.dart';
import 'package:miravelt/core/storage/token_storage.dart';
import 'package:miravelt/features/auth/presentation/auth_controller.dart';
import 'package:miravelt/features/auth/presentation/auth_state.dart';
import 'package:miravelt/features/auth/presentation/splash_screen.dart';

import '../../support/fake_http_client_adapter.dart';
import '../../support/fake_secure_storage_platform.dart';

void main() {
  late FakeHttpClientAdapter adapter;
  late FakeHttpClientAdapter refreshAdapter;
  late TokenStorage tokens;
  late ProviderContainer container;

  Future<void> setUpWith({required bool withSession}) async {
    FlutterSecureStoragePlatform.instance = FakeSecureStoragePlatform();
    tokens = TokenStorage();
    if (withSession) await tokens.saveTokens(accessToken: 'a', refreshToken: 'r');
    adapter = FakeHttpClientAdapter();
    refreshAdapter = FakeHttpClientAdapter();
    final client = ApiClient(baseUrl: 'https://test.invalid/', tokenStorage: tokens, onSessionExpired: () async {});
    client.dio.httpClientAdapter = adapter;
    client.dio.interceptors.whereType<AuthInterceptor>().single.refreshDio.httpClientAdapter = refreshAdapter;
    container = ProviderContainer(overrides: [
      apiClientProvider.overrideWithValue(client),
      tokenStorageProvider.overrideWithValue(tokens),
    ]);
    addTearDown(container.dispose);
  }

  test('no stored session -> unauthenticated', () async {
    await setUpWith(withSession: false);
    expect(await container.read(authControllerProvider.future), isA<AuthUnauthenticated>());
  });

  test('offline / server trouble at launch keeps the session and surfaces an error', () async {
    await setUpWith(withSession: true);
    adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 503, body: {'detail': 'down'}));

    await expectLater(container.read(authControllerProvider.future), throwsA(isA<ApiException>()));
    expect(await tokens.readRefreshToken(), 'r');
  });

  test('a rejected session at launch -> unauthenticated', () async {
    await setUpWith(withSession: true);
    adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 401, body: {'detail': 'expired'}));
    refreshAdapter.queue('POST', '/auth/refresh', const FakeResponse(statusCode: 401, body: {'detail': 'bad'}));

    expect(await container.read(authControllerProvider.future), isA<AuthUnauthenticated>());
  });

  testWidgets('splash offers a retry when the session could not be checked', (tester) async {
    await setUpWith(withSession: true);
    adapter.queue('GET', '/users/me', const FakeResponse(statusCode: 503, body: {'detail': 'down'}));
    await tester.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: const MaterialApp(home: SplashScreen()),
    ));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 50));

    expect(find.text("Couldn't reach Miravelt."), findsOneWidget);
    expect(find.text('Try again'), findsOneWidget);

    await tester.tap(find.text('Sign out'));
    await tester.pump(const Duration(milliseconds: 50));
    expect(container.read(authControllerProvider).valueOrNull, isA<AuthUnauthenticated>());
    expect(await tokens.hasSession(), isFalse);
  });
}
