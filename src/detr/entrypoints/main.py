import sys
from loguru import logger


def train() -> None:
    pass


def main() -> None:
    """Main function"""
    action = 'train'
    if len(sys.argv) > 1:
        action = sys.argv[1]
    if action == 'train':
        train()
    else:
        logger.warning("The action named {action} is not implemented.", action=action)
    sys.exit(0)


if __name__ == '__main__':
    main()
