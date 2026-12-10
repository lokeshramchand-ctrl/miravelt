import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_secure_storage_platform_interface/flutter_secure_storage_platform_interface.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:google_fonts/google_fonts.dart';

import 'package:miravelt/core/network/api_exception.dart';
import 'package:miravelt/core/routing/app_router.dart';
import 'package:miravelt/features/auth/presentation/auth_controller.dart';
import 'package:miravelt/features/auth/presentation/auth_state.dart';

import '../../support/fake_secure_storage_platform.dart';

class _FakeAuth extends AuthController {
  _FakeAuth(this._result);
  final Future<AuthState> Function() _result;

  @override
  Future<AuthState> build() => _result();
}

void main() {
  GoogleFonts.config.allowRuntimeFetching = false;

  setUp(() {
    FlutterSecureStoragePlatform.instance = FakeSecureStoragePlatform();
  });

  Future<String> launch(WidgetTester tester, Future<AuthState> Function() auth) async {
    final container = ProviderContainer(overrides: [authControllerProvider.overrideWith(() => _FakeAuth(auth))]);
    addTearDown(container.dispose);
    final router = container.read(appRouterProvider);
    await tester.pumpWidget(UncontrolledProviderScope(
      container: container,
      child: MaterialApp.router(routerConfig: router),
    ));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 100));
    return router.routeInformationProvider.value.uri.path;
  }

  testWidgets('signed out -> login', (tester) async {
    expect(await launch(tester, () async => const AuthState.unauthenticated()), '/login');
  });

  testWidgets('a failed sign-in attempt stays on the login form, not the splash', (tester) async {
    final container = ProviderContainer(overrides: [
      authControllerProvider.overrideWith(() => _FakeAuth(() async => throw const ApiNetworkException('offline'))),
    ]);
    addTearDown(container.dispose);
    final router = container.read(appRouterProvider);
    await tester.pumpWidget(UncontrolledProviderScope(container: container, child: MaterialApp.router(routerConfig: router)));
    await tester.pump(const Duration(milliseconds: 100));
    router.go('/login');
    await tester.pump(const Duration(milliseconds: 100));
    expect(router.routeInformationProvider.value.uri.path, '/login');
  });

  testWidgets('session could not be checked (offline) -> stays on the splash, not login', (tester) async {
    expect(await launch(tester, () async => throw const ApiNetworkException('offline')), '/splash');
  });
}
