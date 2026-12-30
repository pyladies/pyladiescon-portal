# Translation Guide

The portal uses Django's translation tools. Follow the [setup guide](../developer/setup.md)
before running the commands below from the root of the repository.
If you work without Docker, install GNU gettext as well.

## Available languages

The portal uses English (`en-us`) as its default language. Brazilian Portuguese
(`pt-br`) has a translation catalog in `locale/pt_BR/LC_MESSAGES/django.po`.
The language selector uses the `LANGUAGES` setting in `portal/settings.py`.

## Update a translation

Open the language's `django.po` file. Find the English text in `msgid` and
write your translation in `msgstr`. Keep any placeholders such as `%(name)s`
in the translation. For example, the account page includes this message:

```po
msgid "This account is inactive."
msgstr "Esta conta está inativa."
```

If a message is missing, check that Django can extract it from the template.
For example, `templates/account/account_inactive.html` loads the translation
tags and marks the message for translation:

```html
{% load i18n %}
{% translate "This account is inactive." %}
```

After marking a new message, [refresh the catalog](#create-or-refresh-a-catalog)
and translate the new entry. Then [compile and check the translation](#compile-and-check-the-translation).

## Add a language

Add a pair such as `("fr", "Français"),` to `LANGUAGES` in `portal/settings.py`.
Leave the existing entries in place. Use the language code in the settings
and the locale name for the catalog. For example, `pt-br` maps to `pt_BR`,
while `fr` stays `fr`.

### Create or refresh a catalog

Replace `pt_BR` with the locale you want to translate.

=== "With Docker"

    ```sh
    make create_translations LANG=pt_BR
    ```

=== "Without Docker"

    ```sh
    python manage.py makemessages -l pt_BR
    ```

Django creates or updates `locale/<locale>/LC_MESSAGES/django.po`.
[Translate the entries](#update-a-translation) before compiling.

## Compile and check the translation

=== "With Docker"

    ```sh
    make compile_translations
    ```

=== "Without Docker"

    ```sh
    python manage.py compilemessages
    ```

This generates `django.mo` from the editable `django.po`. Restart the local
server, choose the language in the portal's language selector, click **Go**,
and visit the page containing the message to check your translation.
